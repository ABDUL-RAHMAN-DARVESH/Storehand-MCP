"""MCP resources: store policies and a low-stock report (both Markdown)."""

from __future__ import annotations

import html
import re

from mcp.server.mcpserver.exceptions import ResourceError

from storehand_mcp.app import mcp, state
from storehand_mcp.shopify import ShopifyError
from storehand_mcp.shopify import queries as q
from storehand_mcp.tools.read import stock_status

MAX_POLICY_CHARS = 4000
LOW_STOCK_MAX_ROWS = 100

_TAG_RE = re.compile(r"<[^>]+>")
_BLOCK_RE = re.compile(r"</(p|div|li|h\d)>|<br\s*/?>", re.IGNORECASE)


def html_to_text(body: str) -> str:
    text = _BLOCK_RE.sub("\n", body or "")
    text = html.unescape(_TAG_RE.sub("", text))
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def server_rules_section() -> str:
    s = state.get_settings()
    writes = "enabled" if s.storehand_enable_writes else "DISABLED (read-only mode)"
    return (
        "## Storehand safety rules (enforced by this server)\n\n"
        f"- Write tools: {writes}\n"
        f"- Refund limit: {s.refund_limit} in shop currency. Larger refunds must be done in "
        "the Shopify admin.\n"
        f"- Max price change per step: {s.max_price_change_pct}%\n"
        "- Every write needs a preview, then a confirm_token after the user agrees "
        f"(tokens expire after {s.confirm_token_ttl_seconds}s and work once).\n"
        "- Refunded items are not restocked.\n"
    )


@mcp.resource(
    "store://policies",
    name="store_policies",
    title="Store policies",
    description="The store's refund, shipping, privacy and other policies, plus the safety "
    "rules this server enforces (refund limit, max price change). Read before deciding on "
    "refunds or answering customer policy questions.",
    mime_type="text/markdown",
)
async def store_policies() -> str:
    parts = ["# Store policies\n"]
    try:
        result = await state.get_client().execute(q.SHOP_POLICIES)
    except ShopifyError as exc:
        raise ResourceError(exc.message) from None
    policies = ((result.data or {}).get("shop") or {}).get("shopPolicies")
    if result.errors and policies is None:
        parts.append(
            "_Store policies are not available: the app needs the `read_legal_policies` "
            "scope (see README > Setup)._\n"
        )
    elif not policies:
        parts.append(
            "_No policies are set in this store. Add them in Shopify admin > Settings > "
            "Policies._\n"
        )
    else:
        for p in policies:
            body = html_to_text(p.get("body") or "")
            if len(body) > MAX_POLICY_CHARS:
                body = (
                    body[:MAX_POLICY_CHARS].rstrip() + f"\n\n[truncated; full text: {p.get('url')}]"
                )
            parts.append(f"## {p.get('title') or p.get('type')}\n\n{body or '_(empty)_'}\n")
    parts.append(server_rules_section())
    return "\n".join(parts)


@mcp.resource(
    "store://reports/low-stock",
    name="low_stock_report",
    title="Low-stock report",
    description="Every product variant at or below the low-stock threshold, as a table "
    "sorted from most urgent (oversold / out of stock) to least.",
    mime_type="text/markdown",
)
async def low_stock_report() -> str:
    threshold = state.get_settings().low_stock_threshold
    rows: list[dict] = []
    cursor = None
    try:
        client = state.get_client()
        while len(rows) < LOW_STOCK_MAX_ROWS:
            data = await client.graphql(
                q.CHECK_INVENTORY,
                {"first": 50, "after": cursor, "query": f"inventory_quantity:<={threshold}"},
            )
            conn = data.get("productVariants") or {}
            for v in conn.get("nodes") or []:
                qty = v.get("inventoryQuantity")
                tracked = (v.get("inventoryItem") or {}).get("tracked")
                if qty is None or qty > threshold or tracked is False:
                    continue
                rows.append(v)
            page_info = conn.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                break
            cursor = page_info.get("endCursor")
    except ShopifyError as exc:
        raise ResourceError(exc.message) from None

    rows.sort(key=lambda v: v["inventoryQuantity"])
    out = [f"# Low-stock report (threshold: {threshold})\n"]
    if not rows:
        out.append("No tracked variants are at or below the threshold.")
        return "\n".join(out)
    out.append(f"{len(rows)} variant(s) need attention.\n")
    out.append("| Variant | SKU | Available | Status | Price |")
    out.append("|---|---|---:|---|---:|")
    for v in rows[:LOW_STOCK_MAX_ROWS]:
        qty = v["inventoryQuantity"]
        out.append(
            f"| {v.get('displayName')} | {v.get('sku') or '-'} | {qty} | "
            f"{stock_status(qty, threshold)} | {v.get('price')} |"
        )
    if len(rows) >= LOW_STOCK_MAX_ROWS:
        out.append(f"\n_Showing the first {LOW_STOCK_MAX_ROWS}. Use check_inventory to page._")
    return "\n".join(out)
