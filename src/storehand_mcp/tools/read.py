"""Read-only tools: search_orders, get_order, check_inventory, search_products."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from storehand_mcp import formatting as fmt
from storehand_mcp.app import mcp, state, tool_errors
from storehand_mcp.shopify import ShopifyClient
from storehand_mcp.shopify import queries as q

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)

Limit = Annotated[int, Field(ge=1, le=25, description="Max results to return (1-25).")]
Cursor = Annotated[
    str | None,
    Field(description="Pass next_cursor from a previous call to get the next page."),
]

FulfillmentStatus = Literal[
    "unfulfilled", "partial", "fulfilled", "unshipped", "shipped", "on_hold", "scheduled"
]
FinancialStatus = Literal[
    "paid",
    "pending",
    "authorized",
    "partially_paid",
    "partially_refunded",
    "refunded",
    "voided",
    "expired",
]
OrderState = Literal["open", "closed", "cancelled"]
OrderSort = Literal["newest", "oldest", "highest_total"]

_ORDER_SORT = {
    "newest": ("PROCESSED_AT", True),
    "oldest": ("PROCESSED_AT", False),
    "highest_total": ("TOTAL_PRICE", True),
}

CUSTOMER_HIDDEN = (
    "Customer details hidden: the app needs the read_customers scope and protected "
    "customer data access (see README > Setup)."
)


def stock_status(qty: int | None, threshold: int) -> str | None:
    if qty is None:
        return None
    if qty < 0:
        return "oversold"
    if qty == 0:
        return "out_of_stock"
    if qty <= threshold:
        return "low"
    return "ok"


# --------------------------------------------------------------------- orders


def build_order_query(
    *,
    fulfillment_status: str | None = None,
    financial_status: str | None = None,
    status: str | None = None,
    older_than_days: int | None = None,
    newer_than_days: int | None = None,
    tag: str | None = None,
    text: str | None = None,
    now: datetime | None = None,
) -> str:
    parts: list[str] = []
    if fulfillment_status:
        parts.append(f"fulfillment_status:{fulfillment_status}")
    if financial_status:
        parts.append(f"financial_status:{financial_status}")
    if status:
        parts.append(f"status:{status}")
    if older_than_days is not None:
        parts.append(f"processed_at:<'{fmt.days_ago(older_than_days, now)}'")
    if newer_than_days is not None:
        parts.append(f"processed_at:>'{fmt.days_ago(newer_than_days, now)}'")
    if tag:
        parts.append(f"tag:{fmt.quote_search_value(tag)}")
    if text:
        parts.append(fmt.quote_search_value(text))
    return " ".join(parts)


def _placed(node: dict[str, Any]) -> str | None:
    """When the order was placed: processedAt (backdatable on import), else createdAt."""
    return node.get("processedAt") or node.get("createdAt")


def _order_summary(node: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    return {
        "order": node["name"],
        "id": node["id"],
        "placed": (_placed(node) or "")[:10],
        "age_days": fmt.days_since(_placed(node), now),
        "payment": (node.get("displayFinancialStatus") or "").lower() or None,
        "fulfillment": (node.get("displayFulfillmentStatus") or "").lower() or None,
        "total": fmt.money(node.get("currentTotalPriceSet")),
        "tags": node.get("tags") or [],
        "cancelled": bool(node.get("cancelledAt")),
    }


async def _attach_customers(client: ShopifyClient, orders: list[dict[str, Any]]) -> str | None:
    """Add customer names; if protected data is denied, return a note instead."""
    if not orders:
        return None
    result = await client.execute(q.ORDER_CUSTOMERS, {"ids": [o["id"] for o in orders]})
    names = {}
    for node in (result.data or {}).get("nodes") or []:
        if node and node.get("customer"):
            names[node["id"]] = node["customer"].get("displayName")
    for o in orders:
        o["customer"] = names.get(o["id"])
    if "ACCESS_DENIED" in result.error_codes() or (result.errors and not names):
        return CUSTOMER_HIDDEN
    return None


@mcp.tool(annotations=READ_ONLY)
async def search_orders(
    fulfillment_status: Annotated[
        FulfillmentStatus | None,
        Field(description="Shipping state. 'unfulfilled' = nothing shipped yet."),
    ] = None,
    financial_status: Annotated[
        FinancialStatus | None, Field(description="Payment state, e.g. 'paid', 'refunded'.")
    ] = None,
    status: Annotated[OrderState | None, Field(description="open, closed or cancelled.")] = None,
    older_than_days: Annotated[
        int | None,
        Field(ge=0, le=3650, description="Only orders placed MORE than this many days ago."),
    ] = None,
    newer_than_days: Annotated[
        int | None,
        Field(ge=0, le=3650, description="Only orders placed within the last N days."),
    ] = None,
    tag: Annotated[
        str | None, Field(max_length=60, description="Only orders with this tag.")
    ] = None,
    text: Annotated[
        str | None,
        Field(
            max_length=100,
            description="Free-text search: customer name, email, SKU or words in the order.",
        ),
    ] = None,
    sort: OrderSort = "newest",
    limit: Limit = 10,
    cursor: Cursor = None,
) -> dict[str, Any]:
    """Find orders by shipping status, payment status, age, tag or text. Returns short
    summaries (order name like #1001, date, age in days, statuses, total, customer).

    Use this to answer questions like "which orders are unfulfilled for more than 5 days?"
    (fulfillment_status='unfulfilled', older_than_days=5) or "show refunded orders this week"
    (financial_status='refunded', newer_than_days=7). Then call get_order for full details,
    line items and refundable amounts. Only orders from the last 60 days are visible
    unless the app has the read_all_orders scope.
    """
    query = build_order_query(
        fulfillment_status=fulfillment_status,
        financial_status=financial_status,
        status=status,
        older_than_days=older_than_days,
        newer_than_days=newer_than_days,
        tag=tag,
        text=text,
    )
    sort_key, reverse = _ORDER_SORT[sort]
    with tool_errors():
        client = state.get_client()
        data = await client.graphql(
            q.SEARCH_ORDERS,
            {
                "first": limit,
                "after": cursor,
                "query": query or None,
                "sortKey": sort_key,
                "reverse": reverse,
            },
        )
        conn = data.get("orders") or {}
        orders = [_order_summary(n) for n in conn.get("nodes") or []]
        note = await _attach_customers(client, orders)
    hint = None
    if not orders:
        hint = (
            "No orders matched. Try fewer filters, a different status, or a wider date range. "
            "Orders older than 60 days need the read_all_orders scope."
        )
    return fmt.page(orders, conn.get("pageInfo"), filters=query or "none", note=note, hint=hint)


async def fetch_order(client: ShopifyClient, order: str) -> dict[str, Any]:
    """Look up one order by name (#1001), number (1001) or gid. Raises ToolError if missing."""
    order_gid = fmt.parse_gid(order, "Order")
    if order_gid:
        data = await client.graphql(q.GET_ORDER_BY_ID, {"id": order_gid})
        node = data.get("order")
    else:
        name = fmt.normalise_order_name(order)
        if not name:
            raise ToolError(
                f"'{order}' is not a valid order reference. Use an order name like #1001 "
                "or an id like gid://shopify/Order/123456789."
            )
        data = await client.graphql(
            q.GET_ORDER_BY_NAME, {"query": f"name:{fmt.quote_search_value(name)}"}
        )
        nodes = (data.get("orders") or {}).get("nodes") or []
        node = next((n for n in nodes if n.get("name") == name), None)
    if not node:
        raise ToolError(
            f"Order {order} not found. Use search_orders to find the right order name. "
            "Orders older than 60 days need the read_all_orders scope."
        )
    return node


def order_detail(node: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    items = []
    for li in (node.get("lineItems") or {}).get("nodes") or []:
        items.append(
            {
                "line_item_id": li["id"],
                "name": li.get("name"),
                "sku": li.get("sku"),
                "quantity": li.get("quantity"),
                "refundable_quantity": li.get("refundableQuantity"),
                "unit_price": fmt.money(li.get("originalUnitPriceSet")),
            }
        )
    return {
        "order": node["name"],
        "id": node["id"],
        "placed": (_placed(node) or "")[:10],
        "age_days": fmt.days_since(_placed(node), now),
        "payment": (node.get("displayFinancialStatus") or "").lower() or None,
        "fulfillment": (node.get("displayFulfillmentStatus") or "").lower() or None,
        "cancelled": bool(node.get("cancelledAt")),
        "closed": node.get("closed"),
        "total": fmt.money(node.get("currentTotalPriceSet")),
        "refunded_so_far": fmt.money(node.get("totalRefundedSet")),
        "refundable": node.get("refundable"),
        "note": node.get("note"),
        "tags": node.get("tags") or [],
        "line_items": items,
    }


@mcp.tool(annotations=READ_ONLY)
async def get_order(
    order: Annotated[
        str,
        Field(
            min_length=1,
            max_length=80,
            description="Order name like '#1001' (or '1001'), or an order id from search_orders.",
        ),
    ],
) -> dict[str, Any]:
    """Get full details of ONE order: statuses, total, amount already refunded, whether it
    can be refunded, the order note (often where customers report problems such as
    "damaged"), tags, customer, and every line item with its line_item_id and refundable
    quantity. Call this before create_refund to see what can be refunded.
    """
    with tool_errors():
        client = state.get_client()
        node = await fetch_order(client, order)
        detail = order_detail(node)
        cust = await client.execute(q.ORDER_CUSTOMER_DETAIL, {"id": node["id"]})
    customer = ((cust.data or {}).get("order") or {}).get("customer")
    if customer:
        detail["customer"] = {"name": customer.get("displayName"), "email": customer.get("email")}
    elif cust.errors:
        detail["customer"] = None
        detail["note_customer"] = CUSTOMER_HIDDEN
    else:
        detail["customer"] = None
    return detail


# ------------------------------------------------------------------ inventory


def build_inventory_query(*, product: str | None, sku: str | None, below: int | None) -> str:
    parts: list[str] = []
    if sku:
        parts.append(f"sku:{fmt.quote_search_value(sku)}")
    if product:
        parts.append(f"product_title:{fmt.quote_search_value(product)}")
    if below is not None:
        parts.append(f"inventory_quantity:<={below}")
    return " ".join(parts)


@mcp.tool(annotations=READ_ONLY)
async def check_inventory(
    product: Annotated[
        str | None, Field(max_length=100, description="Product title to check, e.g. 'Cotton Tee'.")
    ] = None,
    sku: Annotated[str | None, Field(max_length=60, description="Exact variant SKU.")] = None,
    low_stock_only: Annotated[
        bool,
        Field(description="Only variants at or below the low-stock threshold."),
    ] = False,
    threshold: Annotated[
        int | None,
        Field(
            ge=0,
            le=100000,
            description="Low-stock threshold (default from server config, usually 5).",
        ),
    ] = None,
    limit: Limit = 10,
    cursor: Cursor = None,
) -> dict[str, Any]:
    """Check stock levels per product variant (size/colour): available quantity across all
    locations, and whether it is low. Use for "how many X do we have?", "is SKU Y in
    stock?" or "what is running low?" (low_stock_only=true). For product details and
    prices use search_products.
    """
    below = None
    if low_stock_only:
        below = threshold if threshold is not None else state.get_settings().low_stock_threshold
    query = build_inventory_query(product=product, sku=sku, below=below)
    with tool_errors():
        client = state.get_client()
        data = await client.graphql(
            q.CHECK_INVENTORY, {"first": limit, "after": cursor, "query": query or None}
        )
    conn = data.get("productVariants") or {}
    results = []
    for v in conn.get("nodes") or []:
        qty = v.get("inventoryQuantity")
        if below is not None and qty is not None and qty > below:
            continue  # double-check the filter on our side
        item = v.get("inventoryItem") or {}
        results.append(
            {
                "variant": v.get("displayName"),
                "variant_id": v.get("id"),
                "product_id": (v.get("product") or {}).get("id"),
                "sku": v.get("sku"),
                "price": v.get("price"),
                "available": qty,
                "tracked": item.get("tracked"),
                "stock_status": stock_status(qty, state.get_settings().low_stock_threshold),
            }
        )
    hint = None
    if not results:
        hint = "No matching variants. Check the spelling, or use search_products to find titles."
    return fmt.page(results, conn.get("pageInfo"), filters=query or "none", hint=hint)


# ------------------------------------------------------------------- products

ProductStatus = Literal["active", "draft", "archived"]
ProductSort = Literal["title", "newest", "inventory_low_first"]
_PRODUCT_SORT = {
    "title": ("TITLE", False),
    "newest": ("CREATED_AT", True),
    "inventory_low_first": ("INVENTORY_TOTAL", False),
}


@mcp.tool(annotations=READ_ONLY)
async def search_products(
    text: Annotated[
        str | None,
        Field(max_length=100, description="Words to search in title, SKU, vendor or type."),
    ] = None,
    status: Annotated[ProductStatus | None, Field(description="Product status filter.")] = None,
    sort: ProductSort = "title",
    limit: Limit = 10,
    cursor: Cursor = None,
) -> dict[str, Any]:
    """Search the product catalog. Returns each product's id, title, status, total stock
    and up to 10 variants with variant_id, SKU, price and stock. Use this to find the
    product_id / variant_id needed by update_product_price, or to answer "what do we sell?"
    """
    parts = []
    if text:
        parts.append(fmt.quote_search_value(text))
    if status:
        parts.append(f"status:{status}")
    sort_key, reverse = _PRODUCT_SORT[sort]
    with tool_errors():
        client = state.get_client()
        data = await client.graphql(
            q.SEARCH_PRODUCTS,
            {
                "first": limit,
                "after": cursor,
                "query": " ".join(parts) or None,
                "sortKey": sort_key,
                "reverse": reverse,
            },
        )
    conn = data.get("products") or {}
    results = []
    for p in conn.get("nodes") or []:
        variants = [
            {
                "variant_id": v["id"],
                "title": v.get("title"),
                "sku": v.get("sku"),
                "price": v.get("price"),
                "available": v.get("inventoryQuantity"),
            }
            for v in (p.get("variants") or {}).get("nodes") or []
        ]
        results.append(
            {
                "product": p.get("title"),
                "product_id": p.get("id"),
                "status": (p.get("status") or "").lower() or None,
                "vendor": p.get("vendor"),
                "type": p.get("productType"),
                "total_stock": p.get("totalInventory") if p.get("tracksInventory") else None,
                "variants": variants,
            }
        )
    hint = None
    if not results:
        hint = "No products matched. Try a shorter search term or remove the status filter."
    return fmt.page(results, conn.get("pageInfo"), hint=hint)
