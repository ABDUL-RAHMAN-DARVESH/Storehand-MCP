"""Server-side safety rules for write tools.

Confirmation tokens
-------------------
A write tool called without `confirm_token` only validates and previews. The
preview carries a token:  <token_id>.<expires>.<hmac>

* The HMAC covers the tool name, token id, expiry and a hash of the exact
  (normalised) arguments, so a token can't be reused for different arguments.
* Tokens expire after CONFIRM_TOKEN_TTL_SECONDS and work once.
* The HMAC key is random per server process, so tokens die on restart.

All of this is enforced in code. Nothing the model says can bypass it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from storehand_mcp.config import Settings


class SafetyError(Exception):
    """A request refused by a safety rule. The message is shown to the model."""


def fingerprint(tool: str, args: dict[str, Any]) -> str:
    canonical = json.dumps({"tool": tool, "args": args}, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass
class VerifiedToken:
    token_id: str


class ConfirmTokens:
    def __init__(
        self,
        ttl_seconds: int,
        *,
        key: bytes | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._ttl = ttl_seconds
        self._key = key or secrets.token_bytes(32)
        self._clock = clock
        self._used: dict[str, float] = {}  # token_id -> expiry
        self._lock = threading.Lock()

    def _sign(self, tool: str, token_id: str, expires: int, fp: str) -> str:
        msg = f"{tool}|{token_id}|{expires}|{fp}".encode()
        mac = hmac.new(self._key, msg, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(mac[:18]).decode().rstrip("=")

    def issue(self, tool: str, args: dict[str, Any]) -> tuple[str, str]:
        """Return (token, token_id)."""
        token_id = secrets.token_hex(6)
        expires = int(self._clock()) + self._ttl
        sig = self._sign(tool, token_id, expires, fingerprint(tool, args))
        return f"{token_id}.{expires}.{sig}", token_id

    def verify_and_consume(self, tool: str, token: str, args: dict[str, Any]) -> VerifiedToken:
        try:
            token_id, expires_s, sig = token.strip().split(".")
            expires = int(expires_s)
        except ValueError:
            raise SafetyError(
                "confirm_token is malformed. Call the tool again without confirm_token "
                "to get a fresh preview and token."
            ) from None
        expected = self._sign(tool, token_id, expires, fingerprint(tool, args))
        if not hmac.compare_digest(sig, expected):
            raise SafetyError(
                "confirm_token does not match: the arguments differ from the preview, the store "
                "data changed since the preview (e.g. price or refund amount), or the token "
                "came from another tool or server session. Nothing was changed. Call again "
                "without confirm_token for a fresh preview."
            )
        now = self._clock()
        if now > expires:
            raise SafetyError(
                "confirm_token has expired. Call again without confirm_token for a fresh preview."
            )
        with self._lock:
            self._used = {k: v for k, v in self._used.items() if v >= now}  # prune
            if token_id in self._used:
                raise SafetyError(
                    "confirm_token was already used. Each confirmation works once; "
                    "preview again if you really want to repeat this action."
                )
            self._used[token_id] = expires
        return VerifiedToken(token_id=token_id)


def require_writes_enabled(settings: Settings) -> None:
    if not settings.storehand_enable_writes:
        raise SafetyError(
            "Write tools are disabled on this server. The store owner can enable them by "
            "setting STOREHAND_ENABLE_WRITES=true in the server's .env file and restarting. "
            "Nothing was changed."
        )


def check_price_change(old: Decimal, new: Decimal, max_pct: Decimal) -> Decimal:
    """Return the % change, or raise SafetyError if the change is not allowed."""
    if new <= 0:
        raise SafetyError("The new price must be greater than 0.")
    if new.as_tuple().exponent < -2:  # type: ignore[operator]
        raise SafetyError("Prices can have at most 2 decimal places.")
    if new == old:
        raise SafetyError(f"The price is already {old}. Nothing to change.")
    if old <= 0:
        raise SafetyError(
            "The current price is 0, so a percentage limit can't be applied. "
            "Change this price in the Shopify admin."
        )
    pct = (abs(new - old) / old * 100).quantize(Decimal("0.1"))
    if pct > max_pct:
        raise SafetyError(
            f"A change from {old} to {new} is {pct}%, above this server's limit of "
            f"{max_pct}% per change (MAX_PRICE_CHANGE_PCT). Make the change in smaller "
            "steps or in the Shopify admin."
        )
    return pct


def check_refund_limit(amount: Decimal, limit: Decimal, currency: str) -> None:
    if amount > limit:
        raise SafetyError(
            f"This refund would be {amount} {currency}, above this server's limit of "
            f"{limit} {currency} (REFUND_LIMIT). Refunds this large need manual approval: "
            "the store owner should issue it from the Shopify admin. Nothing was refunded."
        )
