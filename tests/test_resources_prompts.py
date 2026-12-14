from __future__ import annotations

from mcp import Client

from storehand_mcp import prompts, resources
from storehand_mcp.server import mcp  # full server: tools + resources + prompts
from tests import fixtures as fx

DENIED_POLICIES = [
    {"message": "Access denied for shopPolicies field.", "extensions": {"code": "ACCESS_DENIED"}}
]


def test_html_to_text():
    body = "<p>Returns within <b>30 days</b>.</p><ul><li>Unworn items</li></ul>&amp; more"
    assert resources.html_to_text(body) == "Returns within 30 days.\nUnworn items\n& more"


async def test_policies_resource(shop, settings):
    shop.on(
        "ShopPolicies",
        {
            "shop": {
                "shopPolicies": [
                    {
                        "type": "REFUND_POLICY",
                        "title": "Refund policy",
                        "body": "<p>30-day returns.</p>",
                        "url": "https://x",
                        "updatedAt": "2026-12-01T00:00:00Z",
                    }
                ]
            }
        },
    )
    text = await resources.store_policies()
    assert "## Refund policy\n\n30-day returns." in text
    assert f"Refund limit: {settings.refund_limit}" in text
    assert "DISABLED (read-only mode)" in text


async def test_policies_resource_without_scope(shop):
    shop.on("ShopPolicies", {"shop": {"shopPolicies": None}}, errors=DENIED_POLICIES)
    text = await resources.store_policies()
    assert "read_legal_policies" in text
    assert "Storehand safety rules" in text  # server rules still shown


async def test_policies_resource_empty(shop):
    shop.on("ShopPolicies", {"shop": {"shopPolicies": []}})
    assert "No policies are set" in await resources.store_policies()


async def test_policies_truncated(shop):
    long = "<p>" + "word " * 2000 + "</p>"
    shop.on(
        "ShopPolicies",
        {
            "shop": {
                "shopPolicies": [
                    {
                        "type": "TERMS_OF_SERVICE",
                        "title": "Terms",
                        "body": long,
                        "url": "https://t",
                        "updatedAt": None,
                    }
                ]
            }
        },
    )
    text = await resources.store_policies()
    assert "[truncated; full text: https://t]" in text
    assert len(text) < 6000


async def test_low_stock_report_sorted_and_filtered(shop):
    shop.on(
        "CheckInventory",
        fx.variants_page(
            [
                fx.variant("TEE-M", 3),
                fx.variant("TEE-S", 40),
                fx.variant("TEE-L", -1),
                fx.variant("YOGA-6", 0),
            ]
        ),
    )
    text = await resources.low_stock_report()
    lines = [line for line in text.splitlines() if line.startswith("| Cotton")]
    assert [line.split("|")[2].strip() for line in lines] == ["TEE-L", "YOGA-6", "TEE-M"]
    assert "oversold" in lines[0] and "out_of_stock" in lines[1] and "low" in lines[2]
    assert "TEE-S" not in text
    assert shop.variables("CheckInventory")[0]["query"] == "inventory_quantity:<=5"


async def test_low_stock_report_paginates(shop):
    pages = iter(
        [
            fx.variants_page([fx.variant("A-1", 1)], next_cursor="c1"),
            fx.variants_page([fx.variant("B-2", 2)]),
        ]
    )
    shop.on("CheckInventory", lambda v: next(pages))
    text = await resources.low_stock_report()
    assert "A-1" in text and "B-2" in text
    assert shop.variables("CheckInventory")[1]["after"] == "c1"


async def test_low_stock_report_empty(shop):
    shop.on("CheckInventory", fx.variants_page([]))
    assert "No tracked variants" in await resources.low_stock_report()


def test_prompts_mention_the_right_tools():
    daily = prompts.daily_sales_summary(days=7)
    assert "newer_than_days=7" in daily and "store://reports/low-stock" in daily
    assert "do not change prices or issue refunds" in daily
    unhappy = prompts.find_unhappy_customers()
    assert 'tag="complaint"' in unhappy and "get_order" in unhappy
    assert "Do NOT issue refunds" in unhappy


async def test_resources_and_prompts_over_mcp(shop):
    shop.on("CheckInventory", fx.variants_page([fx.variant("TEE-M", 1)]))
    async with Client(mcp) as c:
        uris = {str(r.uri) for r in (await c.list_resources()).resources}
        prompt_names = {p.name for p in (await c.list_prompts()).prompts}
        report = await c.read_resource("store://reports/low-stock")
        prompt = await c.get_prompt("daily_sales_summary", {"days": "3"})
    assert {"store://policies", "store://reports/low-stock"} <= uris
    assert {"daily_sales_summary", "find_unhappy_customers"} <= prompt_names
    assert "TEE-M" in report.contents[0].text
    assert "newer_than_days=3" in prompt.messages[0].content.text
