"""Async Shopify GraphQL Admin API client.

* Access tokens come from the Dev Dashboard client credentials grant
  (POST /admin/oauth/access_token, grant_type=client_credentials). Tokens live
  24 h; we cache in memory, refresh 5 min before expiry, and refresh once on 401.
* Cost-based throttling: GraphQL returns HTTP 200 with errors[].extensions.code
  == "THROTTLED". We wait for the bucket to refill (using throttleStatus when
  present, otherwise backoff) and retry. 429, 5xx, INTERNAL_SERVER_ERROR and
  network errors are retried with exponential backoff and jitter.
* The token and client secret are never logged, raised in messages or returned.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from storehand_mcp.config import Settings

log = logging.getLogger("storehand.shopify")

TOKEN_REFRESH_MARGIN_S = 300
MAX_ATTEMPTS = 4
BACKOFF_BASE_S = 1.0
BACKOFF_CAP_S = 10.0
# Before a request, wait if the bucket has less than this share left.
LOW_BUCKET_FRACTION = 0.1


class ShopifyError(Exception):
    """An error safe to show to the model: no secrets, includes what to do next."""

    def __init__(self, message: str, *, code: str = "SHOPIFY_ERROR", retryable: bool = False):
        super().__init__(message)
        self.message = message
        self.code = code
        self.retryable = retryable


@dataclass
class GraphQLResponse:
    data: dict[str, Any] | None
    errors: list[dict[str, Any]] = field(default_factory=list)
    cost: dict[str, Any] | None = None

    def error_codes(self) -> set[str]:
        return {str((e.get("extensions") or {}).get("code", "")) for e in self.errors} - {""}


@dataclass
class _Token:
    value: str
    expires_at: float  # monotonic clock
    scopes: frozenset[str]


SleepFn = Callable[[float], Awaitable[None]]


class ShopifyClient:
    def __init__(
        self,
        settings: Settings,
        *,
        http: httpx.AsyncClient | None = None,
        sleep: SleepFn = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        missing = settings.missing_shopify_settings()
        if missing:
            raise ShopifyError(
                "Shopify is not configured. Set these environment variables (in .env, or in "
                "the 'env' section of your MCP client config): "
                + ", ".join(missing)
                + ". See README > Setup.",
                code="NOT_CONFIGURED",
            )
        self._s = settings
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0))
        self._owns_http = http is None
        self._sleep = sleep
        self._clock = clock
        self._token: _Token | None = None
        self._token_lock = asyncio.Lock()
        self._last_throttle: dict[str, Any] | None = None

    # ------------------------------------------------------------------ urls
    @property
    def token_url(self) -> str:
        return f"https://{self._s.shop_domain}/admin/oauth/access_token"

    @property
    def graphql_url(self) -> str:
        return f"https://{self._s.shop_domain}/admin/api/{self._s.shopify_api_version}/graphql.json"

    @property
    def granted_scopes(self) -> frozenset[str]:
        """Scopes as granted, expanded so write_X also counts as read_X.

        Shopify omits read_X from the token response when write_X is granted.
        """
        raw = self._token.scopes if self._token else frozenset()
        implied = {"read_" + s.removeprefix("write_") for s in raw if s.startswith("write_")}
        return frozenset(raw | implied)

    # ----------------------------------------------------------------- token
    async def _get_token(self, *, force: bool = False) -> str:
        async with self._token_lock:
            if (
                not force
                and self._token
                and self._clock() < self._token.expires_at - TOKEN_REFRESH_MARGIN_S
            ):
                return self._token.value
            self._token = await self._fetch_token()
            return self._token.value

    async def _fetch_token(self) -> _Token:
        form = {
            "grant_type": "client_credentials",
            "client_id": self._s.shopify_client_id,
            "client_secret": self._s.shopify_client_secret.get_secret_value(),
        }
        try:
            resp = await self._http.post(
                self.token_url,
                data=form,
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise ShopifyError(
                f"Could not reach {self._s.shop_domain} to get an access token "
                f"({type(exc).__name__}). Check SHOPIFY_STORE and your network.",
                code="NETWORK_ERROR",
                retryable=True,
            ) from None

        if resp.status_code != 200:
            raise ShopifyError(self._token_error_message(resp), code="AUTH_FAILED")

        try:
            body = resp.json()
            value = body["access_token"]
        except (ValueError, KeyError, TypeError):
            raise ShopifyError(
                "Shopify returned an unexpected token response.", code="AUTH_FAILED"
            ) from None
        expires_in = float(body.get("expires_in") or 86399)
        scopes = frozenset(s for s in str(body.get("scope", "")).split(",") if s)
        log.info("Obtained Shopify access token (expires in %ss)", int(expires_in))
        return _Token(value=value, expires_at=self._clock() + expires_in, scopes=scopes)

    def _token_error_message(self, resp: httpx.Response) -> str:
        detail = ""
        try:
            body = resp.json()
            if isinstance(body, dict):
                detail = str(body.get("error_description") or body.get("error") or "")
        except ValueError:
            detail = ""
        detail = detail[:200]
        hints = {
            "app_not_installed": "Install the app on this store from the Dev Dashboard.",
            "shop_not_permitted": (
                "The app and the store must be in the same Dev Dashboard organization "
                "(the store must appear under Dev stores)."
            ),
            "application_cannot_be_found": (
                "Check SHOPIFY_CLIENT_ID (copy it again from the app's Settings page) "
                "and that the app is installed on this store."
            ),
            "invalid_client": "Check SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET.",
        }
        hint = next((h for k, h in hints.items() if k in detail), "")
        if not hint and resp.status_code == 404:
            hint = "Check SHOPIFY_STORE (the store subdomain)."
        if not hint:
            hint = "Check SHOPIFY_STORE, SHOPIFY_CLIENT_ID, SHOPIFY_CLIENT_SECRET and app install."
        msg = f"Could not get a Shopify access token (HTTP {resp.status_code}"
        msg += f": {detail})." if detail else ")."
        return f"{msg} {hint}"

    # --------------------------------------------------------------- graphql
    async def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """Run a query/mutation and return `data`, raising ShopifyError on any error."""
        result = await self.execute(query, variables)
        if result.errors:
            raise self._errors_to_exception(result.errors)
        return result.data or {}

    async def execute(self, query: str, variables: dict[str, Any] | None = None) -> GraphQLResponse:
        """Run a query and return data plus any non-retryable GraphQL errors.

        Use this when partial data is acceptable (e.g. a field denied by scope).
        """
        refreshed = False
        last_error: ShopifyError | None = None

        for attempt in range(MAX_ATTEMPTS):
            await self._respect_bucket()
            token = await self._get_token()
            try:
                resp = await self._http.post(
                    self.graphql_url,
                    json={"query": query, "variables": variables or {}},
                    headers={
                        "X-Shopify-Access-Token": token,
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                )
            except httpx.HTTPError as exc:
                last_error = ShopifyError(
                    f"Network error talking to Shopify ({type(exc).__name__}).",
                    code="NETWORK_ERROR",
                    retryable=True,
                )
                await self._backoff(attempt)
                continue

            status = resp.status_code
            if status == 401 and not refreshed:
                refreshed = True
                await self._get_token(force=True)
                continue
            if status == 429:
                last_error = ShopifyError(
                    "Shopify rate limit reached.", code="THROTTLED", retryable=True
                )
                await self._backoff(attempt, retry_after=resp.headers.get("Retry-After"))
                continue
            if status >= 500:
                last_error = ShopifyError(
                    f"Shopify is having problems (HTTP {status}). Try again shortly.",
                    code="SHOPIFY_UNAVAILABLE",
                    retryable=True,
                )
                await self._backoff(attempt)
                continue
            if status != 200:
                raise ShopifyError(_http_status_message(status), code=f"HTTP_{status}")

            try:
                body = resp.json()
            except ValueError:
                raise ShopifyError(
                    "Shopify returned a response that is not JSON.", code="BAD_RESPONSE"
                ) from None

            cost = (body.get("extensions") or {}).get("cost")
            if cost and cost.get("throttleStatus"):
                self._last_throttle = cost["throttleStatus"]

            result = GraphQLResponse(
                data=body.get("data"), errors=list(body.get("errors") or []), cost=cost
            )
            codes = result.error_codes()
            if "THROTTLED" in codes:
                last_error = ShopifyError(
                    "Shopify rate limit reached.", code="THROTTLED", retryable=True
                )
                await self._sleep(self._throttle_wait(cost, attempt))
                continue
            if "INTERNAL_SERVER_ERROR" in codes:
                last_error = ShopifyError(
                    "Shopify had an internal error. Try again shortly.",
                    code="INTERNAL_SERVER_ERROR",
                    retryable=True,
                )
                await self._backoff(attempt)
                continue
            return result

        assert last_error is not None
        last_error.message += f" Gave up after {MAX_ATTEMPTS} attempts."
        last_error.args = (last_error.message,)
        raise last_error

    # ------------------------------------------------------------ rate limit
    async def _respect_bucket(self) -> None:
        ts = self._last_throttle
        if not ts:
            return
        try:
            maximum = float(ts["maximumAvailable"])
            available = float(ts["currentlyAvailable"])
            restore = float(ts["restoreRate"])
        except (KeyError, TypeError, ValueError):
            return
        floor = maximum * LOW_BUCKET_FRACTION
        if available < floor and restore > 0:
            wait = min((floor - available) / restore, BACKOFF_CAP_S)
            log.info("Shopify cost bucket low (%s/%s); waiting %.1fs", available, maximum, wait)
            self._last_throttle = None
            await self._sleep(wait)

    def _throttle_wait(self, cost: dict[str, Any] | None, attempt: int) -> float:
        try:
            ts = cost["throttleStatus"]  # type: ignore[index]
            needed = float(cost["requestedQueryCost"]) - float(ts["currentlyAvailable"])  # type: ignore[index]
            restore = float(ts["restoreRate"])
            if restore > 0 and needed > 0:
                return min(needed / restore + 0.1, BACKOFF_CAP_S)
        except (KeyError, TypeError, ValueError):
            pass
        return self._backoff_delay(attempt)

    async def _backoff(self, attempt: int, retry_after: str | None = None) -> None:
        delay = self._backoff_delay(attempt)
        if retry_after:
            with contextlib.suppress(ValueError):
                delay = min(max(float(retry_after), 0.0), BACKOFF_CAP_S)
        await self._sleep(delay)

    @staticmethod
    def _backoff_delay(attempt: int) -> float:
        return min(BACKOFF_BASE_S * (2**attempt), BACKOFF_CAP_S) + random.uniform(0, 0.25)

    # ---------------------------------------------------------------- errors
    def _errors_to_exception(self, errors: list[dict[str, Any]]) -> ShopifyError:
        codes = {str((e.get("extensions") or {}).get("code", "")) for e in errors}
        messages = "; ".join(str(e.get("message", "")).strip() for e in errors)[:500]
        if "ACCESS_DENIED" in codes:
            return ShopifyError(
                f"Access denied by Shopify: {messages}. The app is probably missing an access "
                "scope. Add it to the app version in the Dev Dashboard, release, and approve "
                "it on the store.",
                code="ACCESS_DENIED",
            )
        if "MAX_COST_EXCEEDED" in codes:
            return ShopifyError(
                "That request is too large for Shopify. Ask for fewer results (smaller limit).",
                code="MAX_COST_EXCEEDED",
            )
        if "SHOP_INACTIVE" in codes:
            return ShopifyError("The Shopify store is not active.", code="SHOP_INACTIVE")
        return ShopifyError(f"Shopify returned an error: {messages}", code="GRAPHQL_ERROR")

    # ------------------------------------------------------------- lifecycle
    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> ShopifyClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()


def _http_status_message(status: int) -> str:
    return {
        400: "Shopify rejected the request as malformed (HTTP 400).",
        402: "The Shopify store is frozen (HTTP 402); its plan or payment needs attention.",
        403: "Shopify refused the request (HTTP 403).",
        404: "Shopify endpoint not found (HTTP 404). Check SHOPIFY_STORE and SHOPIFY_API_VERSION.",
        423: "The Shopify store is locked or unavailable (HTTP 423).",
    }.get(status, f"Shopify returned HTTP {status}.")
