from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

from storehand_mcp.app import mcp, state
from storehand_mcp.tools import write
from storehand_mcp.tools.write import RefundItem
from tests import fixtures as fx

VARIANT_ID = "gid://shopify/ProductVariant/777"
LINE = "gid://shopify/LineItem/111"


@pytest.fixture
def writes_on(shop, settings):
    settings.storehand_enable_writes = True
    state.tokens = None
    yield shop
    state.tokens = None


def audit_events(settings) -> list[dict]:
    try:
        with open(settings.audit_log_path, encoding="utf-8") as f:
            return [json.loads(line) for line in f]
    except FileNotFoundError:
        return []


def setup_variant(shop, price="799.00"):
    shop.on(
        "GetVariant",
        {
            "productVariant": {
                "id": VARIANT_ID,
                "displayName": "Cotton Tee - M",
                "sku": "TEE-M",
                "price": price,
                "product": {"id": "gid://shopify/Product/42", "title": "Cotton Tee"},
            }
        },
    )
    shop.on(
        "UpdateVariantPrice",
        lambda v: {
            "productVariantsBulkUpdate": {
                "productVariants": [{"id": VARIANT_ID, "price": v["variants"][0]["price"]}],
                "userErrors": [],
            }
        },
    )


def setup_refund(shop, amount="1598.00", refundable_qty=2):
    shop.on(
        "GetOrderByName",
        {"orders": {"nodes": [fx.order_detail(1001, refundable_qty=refundable_qty)]}},
    )
    shop.on(
        "SuggestRefund",
        {
            "order": {
                "id": "gid://shopify/Order/5000001001",
                "name": "#1001",
                "refundable": True,
                "suggestedRefund": {
                    "amountSet": fx.bag(amount),
                    "maximumRefundableSet": fx.bag("1598.00"),
                    "suggestedTransactions": [
                        {
                            "amountSet": fx.bag(amount),
                            "gateway": "bogus",
                            "kind": "SUGGESTED_REFUND",
                            "parentTransaction": {"id": "gid://shopify/OrderTransaction/9"},
                        }
                    ],
                },
            }
        },
    )
    shop.on(
        "CreateRefund",
        {
            "refundCreate": {
                "refund": {"id": "gid://shopify/Refund/1", "totalRefundedSet": fx.bag(amount)},
                "order": {"id": "x", "name": "#1001", "displayFinancialStatus": "REFUNDED"},
                "userErrors": [],
            }
        },
    )


# ------------------------------------------------------------------ writes off


async def test_writes_disabled_by_default(shop, settings):
    assert settings.storehand_enable_writes is False
    with pytest.raises(ToolError, match="STOREHAND_ENABLE_WRITES"):
        await write.update_product_price(variant_id=VARIANT_ID, new_price=Decimal("749"))
    with pytest.raises(ToolError, match="disabled"):
        await write.create_refund(order="#1001")
    assert shop.calls == []
    assert [e["event"] for e in audit_events(settings)] == ["refused", "refused"]


# ----------------------------------------------------------------------- price


async def test_price_preview_then_confirm(writes_on, settings):
    setup_variant(writes_on)
    preview = await write.update_product_price(variant_id=VARIANT_ID, new_price=Decimal("749"))
    assert preview["status"] == "needs_confirmation"
    assert preview["preview"] == (
        "Change price of Cotton Tee - M (SKU TEE-M) from 799.00 to 749.00 (down 6.3%)."
    )
    assert writes_on.variables("UpdateVariantPrice") == []  # nothing changed yet

    done = await write.update_product_price(
        variant_id=VARIANT_ID, new_price=Decimal("749.00"), confirm_token=preview["confirm_token"]
    )
    assert done["status"] == "done" and done["new_price"] == "749.00"
    sent = writes_on.variables("UpdateVariantPrice")[0]
    assert sent == {
        "productId": "gid://shopify/Product/42",
        "variants": [{"id": VARIANT_ID, "price": "749.00"}],
    }
    assert [e["event"] for e in audit_events(settings)] == ["preview", "confirmed", "success"]


async def test_price_token_reuse_blocked(writes_on):
    setup_variant(writes_on)
    p = await write.update_product_price(variant_id=VARIANT_ID, new_price=Decimal("749"))
    await write.update_product_price(
        variant_id=VARIANT_ID, new_price=Decimal("749"), confirm_token=p["confirm_token"]
    )
    with pytest.raises(ToolError, match="already used"):
        await write.update_product_price(
            variant_id=VARIANT_ID, new_price=Decimal("749"), confirm_token=p["confirm_token"]
        )
    assert len(writes_on.variables("UpdateVariantPrice")) == 1


async def test_price_token_for_other_price_rejected(writes_on):
    setup_variant(writes_on)
    p = await write.update_product_price(variant_id=VARIANT_ID, new_price=Decimal("749"))
    with pytest.raises(ToolError, match="does not match"):
        await write.update_product_price(
            variant_id=VARIANT_ID, new_price=Decimal("760"), confirm_token=p["confirm_token"]
        )
    assert writes_on.variables("UpdateVariantPrice") == []


async def test_price_changed_since_preview_rejected(writes_on):
    setup_variant(writes_on, price="799.00")
    p = await write.update_product_price(variant_id=VARIANT_ID, new_price=Decimal("749"))
    setup_variant(writes_on, price="999.00")  # someone changed it in the admin meanwhile
    with pytest.raises(ToolError, match="store data changed"):
        await write.update_product_price(
            variant_id=VARIANT_ID, new_price=Decimal("749"), confirm_token=p["confirm_token"]
        )


async def test_price_over_max_change_refused_without_token(writes_on, settings):
    setup_variant(writes_on)
    with pytest.raises(ToolError, match="above this server's limit"):
        await write.update_product_price(variant_id=VARIANT_ID, new_price=Decimal("1500"))
    assert audit_events(settings)[-1]["event"] == "refused"


async def test_price_bad_variant_id(writes_on):
    with pytest.raises(ToolError, match="not a product variant id"):
        await write.update_product_price(variant_id="TEE-M", new_price=Decimal("749"))
    assert writes_on.calls == []


async def test_price_user_errors_reported(writes_on, settings):
    setup_variant(writes_on)
    writes_on.on(
        "UpdateVariantPrice",
        {
            "productVariantsBulkUpdate": {
                "productVariants": [],
                "userErrors": [{"field": ["price"], "message": "Price is invalid"}],
            }
        },
    )
    p = await write.update_product_price(variant_id=VARIANT_ID, new_price=Decimal("749"))
    with pytest.raises(ToolError, match="Price is invalid. Nothing changed"):
        await write.update_product_price(
            variant_id=VARIANT_ID, new_price=Decimal("749"), confirm_token=p["confirm_token"]
        )
    assert audit_events(settings)[-1]["event"] == "error"


# ---------------------------------------------------------------------- refund


async def test_refund_preview_then_confirm(writes_on, settings):
    setup_refund(writes_on)
    p = await write.create_refund(order="#1001", reason="Damaged item")
    assert p["status"] == "needs_confirmation"
    assert p["amount"] == "1598.00 INR"
    assert "Refund 1598.00 INR on order #1001 (2 x Cotton Tee - M)" in p["preview"]
    assert "will NOT be emailed" in p["preview"]
    assert writes_on.variables("CreateRefund") == []

    done = await write.create_refund(
        order="#1001", reason="Damaged item", confirm_token=p["confirm_token"]
    )
    assert done["status"] == "done"
    assert done["refunded"] == "1598.00 INR"

    sent = writes_on.variables("CreateRefund")[0]
    tid = p["confirm_token"].split(".")[0]
    assert sent["key"] == f"storehand-refund-{tid}"  # idempotency key from the token
    assert sent["input"] == {
        "orderId": "gid://shopify/Order/5000001001",
        "refundLineItems": [{"lineItemId": LINE, "quantity": 2, "restockType": "NO_RESTOCK"}],
        "transactions": [
            {
                "orderId": "gid://shopify/Order/5000001001",
                "amount": "1598.00",
                "gateway": "bogus",
                "kind": "REFUND",
                "parentId": "gid://shopify/OrderTransaction/9",
            }
        ],
        "notify": False,
        "note": "Damaged item",
    }
    events = audit_events(settings)
    assert [e["event"] for e in events] == ["preview", "confirmed", "success"]
    assert events[-1]["amount"] == "1598.00"


async def test_refund_over_limit_refused_no_token(writes_on, settings):
    setup_refund(writes_on, amount="5000.01")
    with pytest.raises(ToolError, match="manual approval"):
        await write.create_refund(order="#1001")
    assert writes_on.variables("CreateRefund") == []
    assert audit_events(settings)[-1]["event"] == "refused"


async def test_refund_limit_from_config(writes_on, settings):
    settings.refund_limit = Decimal("1000")
    setup_refund(writes_on, amount="1598.00")
    with pytest.raises(ToolError, match="1000 INR"):
        await write.create_refund(order="#1001")


async def test_refund_amount_changed_since_preview(writes_on):
    setup_refund(writes_on, amount="799.00")
    p = await write.create_refund(order="#1001")
    setup_refund(writes_on, amount="1598.00")
    with pytest.raises(ToolError, match="store data changed"):
        await write.create_refund(order="#1001", confirm_token=p["confirm_token"])
    assert writes_on.variables("CreateRefund") == []


async def test_refund_token_cannot_be_used_for_other_order_arguments(writes_on):
    setup_refund(writes_on)
    p = await write.create_refund(order="#1001", notify_customer=False)
    with pytest.raises(ToolError, match="does not match"):
        await write.create_refund(
            order="#1001", notify_customer=True, confirm_token=p["confirm_token"]
        )


async def test_refund_selected_items(writes_on):
    setup_refund(writes_on, amount="799.00")
    p = await write.create_refund(
        order="#1001", line_items=[RefundItem(line_item_id=LINE, quantity=1)]
    )
    assert p["items"] == [{"name": "Cotton Tee - M", "quantity": 1}]
    assert writes_on.variables("SuggestRefund")[0]["items"] == [
        {"lineItemId": LINE, "quantity": 1, "restockType": "NO_RESTOCK"}
    ]


async def test_refund_more_than_refundable_refused(writes_on):
    setup_refund(writes_on, refundable_qty=1)
    with pytest.raises(ToolError, match="only 1 can still be refunded"):
        await write.create_refund(
            order="#1001", line_items=[RefundItem(line_item_id=LINE, quantity=2)]
        )


async def test_refund_line_item_from_other_order_refused(writes_on):
    setup_refund(writes_on)
    with pytest.raises(ToolError, match="not part of order #1001"):
        await write.create_refund(
            order="#1001",
            line_items=[RefundItem(line_item_id="gid://shopify/LineItem/999", quantity=1)],
        )


async def test_refund_nothing_refundable(writes_on):
    node = fx.order_detail(1001)
    node["refundable"] = False
    writes_on.on("GetOrderByName", {"orders": {"nodes": [node]}})
    with pytest.raises(ToolError, match="nothing left to refund"):
        await write.create_refund(order="#1001")


async def test_refund_user_errors(writes_on, settings):
    setup_refund(writes_on)
    writes_on.on(
        "CreateRefund",
        {
            "refundCreate": {
                "refund": None,
                "order": None,
                "userErrors": [{"field": None, "message": "Transaction failed"}],
            }
        },
    )
    p = await write.create_refund(order="#1001")
    with pytest.raises(ToolError, match="Transaction failed. Nothing was refunded"):
        await write.create_refund(order="#1001", confirm_token=p["confirm_token"])
    assert audit_events(settings)[-1]["event"] == "error"


async def test_audit_log_has_no_customer_data(writes_on, settings):
    setup_refund(writes_on)
    p = await write.create_refund(order="#1001")
    await write.create_refund(order="#1001", confirm_token=p["confirm_token"])
    text = Path(settings.audit_log_path).read_text(encoding="utf-8").lower()
    assert "priya" not in text and "@" not in text
    assert "shpat" not in text and "shpss" not in text


# ------------------------------------------------------------------ MCP surface


async def test_write_tools_annotated_destructive():
    async with Client(mcp) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    for name in ("update_product_price", "create_refund"):
        a = tools[name].annotations
        assert a.read_only_hint is False and a.destructive_hint is True
        assert "confirm_token" in tools[name].input_schema["properties"]
        assert "confirm_token" not in tools[name].input_schema.get("required", [])


async def test_refund_flow_over_mcp(writes_on):
    setup_refund(writes_on)
    async with Client(mcp) as c:
        r1 = await c.call_tool("create_refund", {"order": "#1001"})
        preview = json.loads(r1.content[0].text)
        r2 = await c.call_tool(
            "create_refund", {"order": "#1001", "confirm_token": "forged.123.abc"}
        )
        r3 = await c.call_tool(
            "create_refund", {"order": "#1001", "confirm_token": preview["confirm_token"]}
        )
    assert preview["status"] == "needs_confirmation"
    assert r2.is_error and "does not match" in r2.content[0].text
    assert not r3.is_error and json.loads(r3.content[0].text)["status"] == "done"
    assert len(writes_on.variables("CreateRefund")) == 1
