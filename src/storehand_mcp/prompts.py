"""MCP prompts: ready-made tasks a store owner can start with one click."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from storehand_mcp.app import mcp


@mcp.prompt(
    title="Daily sales summary",
    description="Summarise recent sales: order count, revenue, payment and shipping status, "
    "late orders and stock to reorder.",
)
def daily_sales_summary(
    days: Annotated[
        int, Field(ge=1, le=31, description="How many past days to cover (1 = last 24 hours).")
    ] = 1,
) -> str:
    period = "the last 24 hours" if days == 1 else f"the last {days} days"
    return f"""Give me a sales summary for {period}.

Steps:
1. Call search_orders with newer_than_days={days}, limit=25. Keep calling with
   cursor=next_cursor until next_cursor is null, so you see every order.
2. Work out: number of orders, total revenue (sum of totals, shop currency), average
   order value, how many are paid vs pending, and how many are cancelled.
3. Call search_orders with fulfillment_status="unfulfilled", older_than_days=3 to find
   orders waiting too long to ship.
4. Read the resource store://reports/low-stock for items to reorder.

Answer in this format, short and scannable:
- **Headline**: one sentence (orders, revenue, compared with what is normal if you can tell).
- **Numbers**: a small table.
- **Needs attention**: late orders (order name + age), oversold or out-of-stock items.
- **Suggested next steps**: at most 3 bullets.

This is a read-only task: do not change prices or issue refunds."""


@mcp.prompt(
    title="Find unhappy customers",
    description="Find orders whose customers are likely unhappy (complaints, damage, late "
    "shipping, refunds) and suggest what to do for each.",
)
def find_unhappy_customers(
    days: Annotated[
        int, Field(ge=1, le=60, description="How many past days of orders to check.")
    ] = 30,
) -> str:
    return f"""Find customers who are probably unhappy, from orders in the last {days} days.

Look for these signals:
1. Orders tagged "complaint": search_orders with tag="complaint", newer_than_days={days}.
2. Late shipping: search_orders with fulfillment_status="unfulfilled", older_than_days=5.
3. Refunds already happening: search_orders with financial_status="partially_refunded",
   and again with financial_status="refunded", newer_than_days={days}.
4. For each candidate order, call get_order and read the note: words like damaged,
   broken, wrong item, late, where is my order, refund, cancel are strong signals.

Then give me a table sorted from most to least urgent with: order, customer (if
visible), problem in a few words, days waiting, order total, and a suggested action
(reply with an apology, ship today, partial refund, full refund, or no action).

Do NOT issue refunds or change anything in this task. If you suggest a refund, tell me
the amount and which items, and I will decide. Refunds above the store's limit
(see store://policies) must be done in the Shopify admin."""
