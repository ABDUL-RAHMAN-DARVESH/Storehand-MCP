"""Check storehand-mcp against your real dev store.

    uv run python scripts/live_check.py            # connection + read-only checks
    uv run python scripts/live_check.py --write    # also change a price, then revert it
    uv run python scripts/live_check.py --refund "#1025"   # also run a real refund (careful)

Reads SHOPIFY_* settings from .env. Never prints tokens or secrets.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from decimal import Decimal

from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

from storehand_mcp.app import state
from storehand_mcp.config import Settings
from storehand_mcp.server import mcp
from storehand_mcp.shopify import ShopifyClient, ShopifyError
from storehand_mcp.shopify import queries as q
from storehand_mcp.tools import read, write

OK = "[ OK ]"
FAIL = "[FAIL]"


async def check_connection(client: ShopifyClient) -> bool:
    data = await client.graphql(q.SHOP_INFO)
    shop = data["shop"]
    print(f"{OK} token obtained; connected to '{shop['name']}' ({shop['myshopifyDomain']})")
    print(f"       currency: {shop['currencyCode']}")
    scopes = sorted(client.granted_scopes)
    print(f"       granted scopes: {', '.join(scopes) or '(none reported)'}")
    wanted = {"read_orders", "write_orders", "read_products", "write_products", "read_inventory"}
    missing = wanted - set(scopes)
    if missing:
        print(f"       note: missing scopes {sorted(missing)}; some tools will not work yet")
    if shop["currencyCode"] != "INR":
        print("       note: store currency is not INR; REFUND_LIMIT is in the store's currency")
    return True


class Checks:
    def __init__(self) -> None:
        self.failed = 0

    def expect(self, ok: bool, label: str, detail: str = "") -> None:
        if not ok:
            self.failed += 1
        print(f"{OK if ok else FAIL} {label}" + (f"\n       {detail}" if detail else ""))


async def check_read_tools(c: Checks) -> None:
    r = await read.search_orders(limit=5)
    c.expect(
        r["count"] > 0,
        f"search_orders: {r['count']} recent orders, next_cursor={'yes' if r['next_cursor'] else 'no'}",
    )
    if r["next_cursor"]:
        r2 = await read.search_orders(limit=5, cursor=r["next_cursor"])
        overlap = {o["order"] for o in r["results"]} & {o["order"] for o in r2["results"]}
        c.expect(
            r2["count"] > 0 and not overlap, f"pagination: page 2 has {r2['count']} new orders"
        )
    if r["results"]:
        o = r["results"][0]
        print(
            f"       e.g. {o['order']} placed {o['placed']} ({o['age_days']}d) "
            f"{o['payment']}/{o['fulfillment']} {o['total']} customer={o.get('customer')}"
        )
        if r.get("note"):
            print(f"       note: {r['note']}")

    late = await read.search_orders(fulfillment_status="unfulfilled", older_than_days=5)
    ages = [o["age_days"] for o in late["results"]]
    c.expect(
        late["count"] > 0 and all(a is not None and a >= 5 for a in ages),
        f"unfulfilled older than 5 days: {[o['order'] for o in late['results']]} ages={ages}",
    )
    fulfilled = await read.search_orders(fulfillment_status="fulfilled")
    c.expect(
        all(o["fulfillment"] == "fulfilled" for o in fulfilled["results"]),
        f"fulfilled filter: {fulfilled['count']} orders, all fulfilled",
    )
    complaint = await read.search_orders(tag="complaint")
    c.expect(
        complaint["count"] > 0,
        f"tag filter 'complaint': {[o['order'] for o in complaint['results']]}",
    )

    name = (late["results"] or r["results"])[0]["order"]
    d = await read.get_order(order=name)
    c.expect(
        d["order"] == name and d["line_items"],
        f"get_order {name}: {len(d['line_items'])} line items, refundable={d['refundable']}, customer={d.get('customer')}",
    )
    d2 = await read.get_order(order=name.lstrip("#"))
    c.expect(d2["id"] == d["id"], "get_order accepts '1001' without '#'")
    d3 = await read.get_order(order=d["id"])
    c.expect(d3["order"] == name, "get_order accepts a gid")
    try:
        await read.get_order(order="#99999")
        c.expect(False, "get_order #99999 should fail")
    except ToolError as exc:
        c.expect("not found" in str(exc), f"get_order missing order -> helpful error: {exc}")

    p = await read.search_products(limit=3)
    c.expect(p["count"] > 0, f"search_products: {[x['product'] for x in p['results']]}")
    tee = await read.search_products(text="Cotton Tee")
    c.expect(
        any(x["product"] == "Cotton Tee" for x in tee["results"]),
        "search_products text='Cotton Tee'",
    )

    inv = await read.check_inventory(product="Cotton Tee")
    c.expect(
        inv["count"] > 0,
        "check_inventory product='Cotton Tee': "
        + ", ".join(f"{v['sku']}={v['available']}" for v in inv["results"]),
    )
    sku = await read.check_inventory(sku="TEE-M")
    c.expect(
        [v["sku"] for v in sku["results"]] == ["TEE-M"],
        f"check_inventory sku='TEE-M': {[v['sku'] for v in sku['results']]}",
    )
    low = await read.check_inventory(low_stock_only=True, limit=25)
    c.expect(
        low["count"] > 0 and all(v["available"] <= 5 for v in low["results"]),
        "low stock (<=5): " + ", ".join(f"{v['sku']}={v['available']}" for v in low["results"]),
    )


async def check_price_write(c: Checks) -> None:
    mug = await read.check_inventory(sku="MUG-WHT")
    if not mug["results"]:
        c.expect(False, "price write: variant MUG-WHT not found (run scripts/seed_store.py)")
        return
    v = mug["results"][0]
    old = Decimal(v["price"])
    new = (old * Decimal("1.1")).quantize(Decimal("0.01"))

    p = await write.update_product_price(variant_id=v["variant_id"], new_price=new)
    c.expect(p["status"] == "needs_confirmation", f"price preview: {p['preview']}")
    try:
        await write.update_product_price(variant_id=v["variant_id"], new_price=old * 3)
        c.expect(False, "price +200% should be refused")
    except ToolError as exc:
        c.expect("limit" in str(exc), "price +200% refused by MAX_PRICE_CHANGE_PCT")
    done = await write.update_product_price(
        variant_id=v["variant_id"], new_price=new, confirm_token=p["confirm_token"]
    )
    c.expect(Decimal(done["new_price"]) == new, f"price confirmed: {done['message']}")
    try:
        await write.update_product_price(
            variant_id=v["variant_id"], new_price=new, confirm_token=p["confirm_token"]
        )
        c.expect(False, "token reuse should be refused")
    except ToolError as exc:
        c.expect(True, f"token reuse refused: {exc}")
    back = await write.update_product_price(variant_id=v["variant_id"], new_price=old)
    reverted = await write.update_product_price(
        variant_id=v["variant_id"], new_price=old, confirm_token=back["confirm_token"]
    )
    c.expect(Decimal(reverted["new_price"]) == old, f"price reverted: {reverted['message']}")


async def check_refund(c: Checks, order: str) -> None:
    detail = await read.get_order(order=order)
    print(
        f"       {detail['order']}: total {detail['total']}, refunded so far {detail['refunded_so_far']}"
    )
    p = await write.create_refund(order=order, reason="storehand live check")
    c.expect(p["status"] == "needs_confirmation", f"refund preview: {p['preview']}")
    done = await write.create_refund(
        order=order, reason="storehand live check", confirm_token=p["confirm_token"]
    )
    c.expect(
        done["status"] == "done",
        f"refund done: {done['message']} (payment now: {done['order_payment_status']})",
    )
    try:
        await write.create_refund(order=order)
        c.expect(False, "second refund should be refused")
    except ToolError as exc:
        c.expect(True, f"second refund refused: {exc}")


async def check_mcp_end_to_end(c: Checks) -> None:
    """The real server over the MCP protocol (in-process), against the live store."""
    async with Client(mcp) as client:
        tools = {t.name for t in (await client.list_tools()).tools}
        c.expect(
            {
                "search_orders",
                "get_order",
                "check_inventory",
                "search_products",
                "update_product_price",
                "create_refund",
            }
            <= tools,
            f"MCP tools/list: {sorted(tools)}",
        )
        r = await client.call_tool("search_orders", {"tag": "complaint", "limit": 3})
        c.expect(
            not r.is_error and "#" in r.content[0].text,
            "MCP tools/call search_orders(tag=complaint)",
        )
        bad = await client.call_tool("get_order", {"order": "#99999"})
        c.expect(
            bad.is_error and "not found" in bad.content[0].text, "MCP tools/call error is readable"
        )
        report = await client.read_resource("store://reports/low-stock")
        c.expect(
            "Low-stock report" in report.contents[0].text,
            "MCP resources/read store://reports/low-stock",
        )
        pol = await client.read_resource("store://policies")
        c.expect(
            "Storehand safety rules" in pol.contents[0].text, "MCP resources/read store://policies"
        )
        pr = await client.get_prompt("daily_sales_summary", {"days": "1"})
        c.expect(
            "search_orders" in pr.messages[0].content.text, "MCP prompts/get daily_sales_summary"
        )


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="test a price change + revert")
    parser.add_argument("--refund", metavar="ORDER", help="run a real refund on this order")
    args = parser.parse_args()

    settings = Settings()
    if args.write or args.refund:
        # Enable writes for this check only; .env is not changed.
        settings.storehand_enable_writes = True
    c = Checks()
    try:
        async with ShopifyClient(settings) as client:
            state.settings, state.client = settings, client
            await check_connection(client)
            await check_read_tools(c)
            await check_mcp_end_to_end(c)
            if args.write:
                await check_price_write(c)
            if args.refund:
                await check_refund(c, args.refund)
            if args.write or args.refund:
                print(f"       audit log: {settings.audit_log_path}")
    except ShopifyError as exc:
        print(f"{FAIL} {exc.message}")
        return 1
    print(f"\n{'all checks passed' if not c.failed else f'{c.failed} check(s) failed'}")
    return 1 if c.failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
