from __future__ import annotations

from datetime import UTC, datetime

import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

from storehand_mcp.app import mcp
from storehand_mcp.formatting import quote_search_value
from storehand_mcp.tools import read
from tests import fixtures as fx

DENIED = [{"message": "Access denied for customer field.", "extensions": {"code": "ACCESS_DENIED"}}]


# ----------------------------------------------------------------- search_orders


def test_order_query_builder():
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    q = read.build_order_query(
        fulfillment_status="unfulfilled",
        financial_status="paid",
        older_than_days=5,
        tag="vip",
        text="Priya",
        now=now,
    )
    assert q == (
        "fulfillment_status:unfulfilled financial_status:paid "
        'processed_at:<\'2026-12-07T12:00:00Z\' tag:"vip" "Priya"'
    )


def test_search_text_cannot_inject_filters():
    # A quote in user text must not close the string and add a new filter.
    assert quote_search_value('x" OR status:closed') == '"x\\" OR status:closed"'


async def test_search_orders_summary_and_pagination(shop):
    shop.on("SearchOrders", fx.orders_page([fx.order_summary(1001, 9)], next_cursor="abc"))
    shop.on(
        "OrderCustomers",
        {"nodes": [{"id": "gid://shopify/Order/5000001001", "customer": {"displayName": "Priya"}}]},
    )
    r = await read.search_orders(fulfillment_status="unfulfilled", older_than_days=5, limit=5)

    assert r["count"] == 1
    assert r["next_cursor"] == "abc"
    assert "cursor=next_cursor" in r["more"]
    o = r["results"][0]
    assert o == {
        "order": "#1001",
        "id": "gid://shopify/Order/5000001001",
        "placed": o["placed"],
        "age_days": 9,
        "payment": "paid",
        "fulfillment": "unfulfilled",
        "total": "1598.00 INR",
        "tags": [],
        "cancelled": False,
        "customer": "Priya",
    }
    sent = shop.variables("SearchOrders")[0]
    assert sent["first"] == 5
    assert sent["sortKey"] == "PROCESSED_AT" and sent["reverse"] is True
    assert "fulfillment_status:unfulfilled" in sent["query"]
    assert "processed_at:<" in sent["query"]


async def test_search_orders_passes_cursor(shop):
    shop.on("SearchOrders", fx.orders_page([]))
    shop.on("OrderCustomers", {"nodes": []})
    await read.search_orders(cursor="abc")
    assert shop.variables("SearchOrders")[0]["after"] == "abc"


async def test_search_orders_customer_denied_degrades(shop):
    shop.on("SearchOrders", fx.orders_page([fx.order_summary(1001, 9)]))
    shop.on("OrderCustomers", {"nodes": [{"id": "x", "customer": None}]}, errors=DENIED)
    r = await read.search_orders()
    assert r["results"][0]["customer"] is None
    assert "read_customers" in r["note"]


async def test_search_orders_empty_has_hint(shop):
    shop.on("SearchOrders", fx.orders_page([]))
    r = await read.search_orders(financial_status="voided")
    assert r["count"] == 0
    assert r["next_cursor"] is None
    assert "Try fewer filters" in r["hint"]


async def test_shopify_error_becomes_tool_error(shop):
    shop.on(
        "SearchOrders", None, errors=[{"message": "nope", "extensions": {"code": "ACCESS_DENIED"}}]
    )
    with pytest.raises(ToolError, match="missing an access scope"):
        await read.search_orders()


# --------------------------------------------------------------------- get_order


@pytest.mark.parametrize("ref", ["#1001", "1001", " #1001 "])
async def test_get_order_by_name(shop, ref):
    shop.on("GetOrderByName", {"orders": {"nodes": [fx.order_detail(1001)]}})
    shop.on(
        "OrderCustomerDetail", {"order": {"customer": {"displayName": "Priya", "email": "p@x"}}}
    )
    d = await read.get_order(order=ref)
    assert d["order"] == "#1001"
    assert d["note"].startswith("Item arrived damaged")
    assert d["refundable"] is True
    assert d["line_items"] == [
        {
            "line_item_id": "gid://shopify/LineItem/111",
            "name": "Cotton Tee - M",
            "sku": "TEE-M",
            "quantity": 2,
            "refundable_quantity": 2,
            "unit_price": "799.00 INR",
        }
    ]
    assert d["customer"] == {"name": "Priya", "email": "p@x"}
    assert shop.variables("GetOrderByName")[0]["query"] == 'name:"#1001"'


async def test_get_order_by_gid(shop):
    shop.on("GetOrder", {"order": fx.order_detail(1001)})
    shop.on("OrderCustomerDetail", {"order": {"customer": None}}, errors=DENIED)
    d = await read.get_order(order="gid://shopify/Order/5000001001")
    assert d["order"] == "#1001"
    assert d["customer"] is None
    assert "read_customers" in d["note_customer"]


async def test_get_order_not_found(shop):
    shop.on("GetOrderByName", {"orders": {"nodes": []}})
    with pytest.raises(ToolError, match="not found. Use search_orders"):
        await read.get_order(order="#9999")


async def test_get_order_ignores_fuzzy_name_match(shop):
    # Shopify search can return a near match; we only accept the exact name.
    shop.on("GetOrderByName", {"orders": {"nodes": [fx.order_detail(10011)]}})
    with pytest.raises(ToolError, match="not found"):
        await read.get_order(order="#1001")


@pytest.mark.parametrize("ref", ["gid://shopify/Product/1", "#10 01", "drop table"])
async def test_get_order_rejects_bad_reference(shop, ref):
    with pytest.raises(ToolError):
        await read.get_order(order=ref)
    assert shop.calls == []  # rejected before calling Shopify


# --------------------------------------------------------------- check_inventory


def test_stock_status():
    assert read.stock_status(-1, 5) == "oversold"
    assert read.stock_status(0, 5) == "out_of_stock"
    assert read.stock_status(5, 5) == "low"
    assert read.stock_status(6, 5) == "ok"
    assert read.stock_status(None, 5) is None


async def test_check_inventory_by_product(shop):
    shop.on("CheckInventory", fx.variants_page([fx.variant("TEE-S", 40), fx.variant("TEE-M", 1)]))
    r = await read.check_inventory(product="Cotton Tee")
    assert [(v["sku"], v["available"], v["stock_status"]) for v in r["results"]] == [
        ("TEE-S", 40, "ok"),
        ("TEE-M", 1, "low"),
    ]
    assert shop.variables("CheckInventory")[0]["query"] == 'product_title:"Cotton Tee"'


async def test_check_inventory_low_stock_filters_on_our_side_too(shop):
    # Even if Shopify ignored the filter, we never report a well-stocked item as low.
    shop.on("CheckInventory", fx.variants_page([fx.variant("TEE-S", 40), fx.variant("TEE-L", -1)]))
    r = await read.check_inventory(low_stock_only=True)
    assert [v["sku"] for v in r["results"]] == ["TEE-L"]
    assert r["results"][0]["stock_status"] == "oversold"
    assert "inventory_quantity:<=5" in shop.variables("CheckInventory")[0]["query"]


async def test_check_inventory_custom_threshold(shop):
    shop.on("CheckInventory", fx.variants_page([]))
    r = await read.check_inventory(low_stock_only=True, threshold=10)
    assert "inventory_quantity:<=10" in shop.variables("CheckInventory")[0]["query"]
    assert "No matching variants" in r["hint"]


# --------------------------------------------------------------- search_products


async def test_search_products(shop):
    shop.on(
        "SearchProducts",
        {"products": {"pageInfo": {"hasNextPage": False}, "nodes": [fx.product()]}},
    )
    r = await read.search_products(text="tee", status="active")
    p = r["results"][0]
    assert p["product"] == "Cotton Tee"
    assert p["status"] == "active"
    assert p["total_stock"] == 41
    assert p["variants"][0]["variant_id"] == "gid://shopify/ProductVariant/1"
    sent = shop.variables("SearchProducts")[0]
    assert sent["query"] == '"tee" status:active'
    assert sent["sortKey"] == "TITLE"


async def test_search_products_untracked_stock_is_none(shop):
    shop.on(
        "SearchProducts",
        {"products": {"pageInfo": {}, "nodes": [fx.product(tracks=False)]}},
    )
    r = await read.search_products()
    assert r["results"][0]["total_stock"] is None


# ------------------------------------------------------------------ MCP surface

EXPECTED_READ_TOOLS = {"search_orders", "get_order", "check_inventory", "search_products"}


async def test_tools_listed_over_mcp_with_good_schemas():
    async with Client(mcp) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert tools.keys() >= EXPECTED_READ_TOOLS
    for name in EXPECTED_READ_TOOLS:
        t = tools[name]
        assert t.description and len(t.description) > 80, f"{name} needs a real description"
        assert t.annotations and t.annotations.read_only_hint is True
    limit = tools["search_orders"].input_schema["properties"]["limit"]
    assert limit["maximum"] == 25 and limit["minimum"] == 1
    assert tools["get_order"].input_schema["required"] == ["order"]


async def test_tool_call_over_mcp(shop):
    shop.on("SearchOrders", fx.orders_page([fx.order_summary(1001, 9)]))
    shop.on("OrderCustomers", {"nodes": []})
    async with Client(mcp) as c:
        result = await c.call_tool("search_orders", {"fulfillment_status": "unfulfilled"})
    assert not result.is_error
    assert "#1001" in result.content[0].text


async def test_invalid_arguments_rejected_over_mcp(shop):
    async with Client(mcp) as c:
        result = await c.call_tool("search_orders", {"limit": 500})
    assert result.is_error
    assert shop.calls == []
