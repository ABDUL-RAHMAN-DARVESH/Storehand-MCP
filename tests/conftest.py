from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest
import respx

from storehand_mcp.config import Settings
from storehand_mcp.shopify.client import ShopifyClient

STORE = "test-store"
TOKEN_URL = f"https://{STORE}.myshopify.com/admin/oauth/access_token"
GRAPHQL_URL = f"https://{STORE}.myshopify.com/admin/api/2026-10/graphql.json"
SECRET = "shpss_TEST_SECRET_DO_NOT_LEAK"
ACCESS_TOKEN = "shpat_TEST_TOKEN_DO_NOT_LEAK"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class SleepRecorder:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def token_response(token: str = ACCESS_TOKEN, expires_in: int = 86399) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "access_token": token,
            "scope": "read_orders,read_products,read_inventory",
            "expires_in": expires_in,
        },
    )


def gql_ok(data: dict, available: int = 1990) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "data": data,
            "extensions": {
                "cost": {
                    "requestedQueryCost": 10,
                    "actualQueryCost": 10,
                    "throttleStatus": {
                        "maximumAvailable": 2000,
                        "currentlyAvailable": available,
                        "restoreRate": 100,
                    },
                }
            },
        },
    )


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        shopify_store=STORE,
        shopify_client_id="client-id-123",
        shopify_client_secret=SECRET,
        audit_log_path=str(tmp_path / "audit.log.jsonl"),
    )


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def sleeper() -> SleepRecorder:
    return SleepRecorder()


@pytest.fixture
def mock_shopify():
    with respx.mock(assert_all_called=False) as router:
        yield router


@pytest.fixture
async def client(settings, clock, sleeper, mock_shopify):
    http = httpx.AsyncClient()
    c = ShopifyClient(settings, http=http, sleep=sleeper, clock=clock)
    yield c
    await http.aclose()


_OP_RE = re.compile(r"\b(?:query|mutation)\s+(\w+)")


class FakeShopify:
    """Answers GraphQL calls by operation name and records what was sent.

    shop.on("SearchOrders", {"orders": {...}})            -> fixed data
    shop.on("GetOrder", lambda variables: {...})          -> computed data
    shop.on("OrderCustomers", data, errors=[...])         -> data + GraphQL errors
    """

    def __init__(self) -> None:
        self.handlers: dict[str, tuple[Any, list | None]] = {}
        self.calls: list[tuple[str, dict]] = []

    def on(self, op: str, data: Any, errors: list | None = None) -> None:
        self.handlers[op] = (data, errors)

    def variables(self, op: str) -> list[dict]:
        return [v for name, v in self.calls if name == op]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        op = _OP_RE.search(body["query"]).group(1)
        variables = body.get("variables") or {}
        self.calls.append((op, variables))
        if op not in self.handlers:
            raise AssertionError(f"unexpected GraphQL operation {op}")
        data, errors = self.handlers[op]
        if callable(data):
            data = data(variables)
        payload: dict[str, Any] = {"data": data}
        if errors:
            payload["errors"] = errors
        return httpx.Response(200, json=payload)


@pytest.fixture
async def shop(settings, mock_shopify, sleeper, clock):
    """A FakeShopify wired into the global tool state."""
    from storehand_mcp.app import state

    fake = FakeShopify()
    mock_shopify.post(TOKEN_URL).mock(return_value=token_response())
    mock_shopify.post(GRAPHQL_URL).mock(side_effect=fake)
    http = httpx.AsyncClient()
    old = (state.settings, state.client)
    state.settings = settings
    state.client = ShopifyClient(settings, http=http, sleep=sleeper, clock=clock)
    yield fake
    state.settings, state.client = old
    await http.aclose()
