"""Helpers that turn Shopify data into small, model-friendly summaries."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

GID_RE = re.compile(r"^gid://shopify/(?P<type>[A-Za-z]+)/(?P<id>\d+)$")
ORDER_NAME_RE = re.compile(r"^#?(?P<num>[A-Za-z0-9-]{1,30})$")


def utcnow() -> datetime:
    return datetime.now(UTC)


def money(bag: dict[str, Any] | None) -> str | None:
    """MoneyBag -> '2300.00 INR' (shop currency)."""
    if not bag:
        return None
    shop = bag.get("shopMoney") or {}
    amount, currency = shop.get("amount"), shop.get("currencyCode")
    if amount is None:
        return None
    try:
        value = Decimal(str(amount)).quantize(Decimal("0.01"))
    except InvalidOperation:
        return f"{amount} {currency or ''}".strip()
    return f"{value} {currency or ''}".strip()


def money_amount(bag: dict[str, Any] | None) -> Decimal | None:
    if not bag:
        return None
    amount = (bag.get("shopMoney") or {}).get("amount")
    if amount is None:
        return None
    try:
        return Decimal(str(amount))
    except InvalidOperation:
        return None


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def days_since(value: str | None, now: datetime | None = None) -> int | None:
    dt = parse_dt(value)
    if dt is None:
        return None
    return max(((now or utcnow()) - dt).days, 0)


def shopify_time(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def days_ago(days: int, now: datetime | None = None) -> str:
    return shopify_time((now or utcnow()) - timedelta(days=days))


def quote_search_value(text: str) -> str:
    """Quote free text for Shopify search syntax so it cannot inject filters."""
    cleaned = " ".join(text.split())[:100]
    cleaned = cleaned.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{cleaned}"'


def gid(kind: str, value: str | int) -> str:
    return f"gid://shopify/{kind}/{value}"


def parse_gid(value: str, kind: str) -> str | None:
    """Return the gid if `value` is a gid of `kind` or a plain numeric id."""
    value = value.strip()
    m = GID_RE.match(value)
    if m:
        return value if m.group("type") == kind else None
    if value.isdigit() and len(value) >= 6:  # numeric ids are long; order numbers are short
        return gid(kind, value)
    return None


def normalise_order_name(value: str) -> str | None:
    """'1001', '#1001' -> '#1001'. Returns None if it doesn't look like an order name."""
    m = ORDER_NAME_RE.match(value.strip())
    if not m:
        return None
    return f"#{m.group('num')}"


def page(items: list[dict[str, Any]], page_info: dict[str, Any] | None, **extra: Any) -> dict:
    page_info = page_info or {}
    has_next = bool(page_info.get("hasNextPage"))
    out: dict[str, Any] = {"count": len(items), "results": items}
    out["next_cursor"] = page_info.get("endCursor") if has_next else None
    if has_next:
        out["more"] = "More results exist. Call again with cursor=next_cursor to see them."
    out.update({k: v for k, v in extra.items() if v is not None})
    return out
