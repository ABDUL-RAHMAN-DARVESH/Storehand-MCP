"""Write tools: update_product_price and create_refund.

Both follow the same two-step flow, enforced by safety.ConfirmTokens:
  1. call without confirm_token -> validate, apply limits, return a preview + token
  2. call again with the same arguments + confirm_token -> execute
Every attempt is written to the audit log.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from storehand_mcp import audit
from storehand_mcp import formatting as fmt
from storehand_mcp.app import mcp, state, tool_errors
from storehand_mcp.safety import (
    SafetyError,
    check_price_change,
    check_refund_limit,
    require_writes_enabled,
)
from storehand_mcp.shopify import ShopifyError
from storehand_mcp.shopify import queries as q
from storehand_mcp.tools.read import fetch_order

ConfirmToken = Annotated[
    str | None,
    Field(
        max_length=200,
        description=(
            "Leave empty on the first call to get a preview. Only after the user has seen "
            "the preview and clearly agreed, call again with the SAME arguments plus the "
            "confirm_token from the preview."
        ),
    ),
]

HOW_TO_CONFIRM = (
    "Nothing has changed yet. Show this preview to the user and ask for a clear yes. "
    "If they agree, call this tool again with exactly the same arguments plus confirm_token. "
    "If they don't, do nothing."
)


def _needs_confirmation(preview: str, token: str, ttl: int, **details: Any) -> dict[str, Any]:
    return {
        "status": "needs_confirmation",
        "preview": preview,
        **details,
        "confirm_token": token,
        "expires_in_seconds": ttl,
        "next_step": HOW_TO_CONFIRM,
    }


# --------------------------------------------------------- update_product_price


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True
    )
)
async def update_product_price(
    variant_id: Annotated[
        str,
        Field(
            min_length=1,
            max_length=80,
            description="The variant_id from search_products or check_inventory "
            "(gid://shopify/ProductVariant/...).",
        ),
    ],
    new_price: Annotated[
        Decimal,
        Field(gt=0, max_digits=12, description="New price in the shop's currency, e.g. 749.00."),
    ],
    confirm_token: ConfirmToken = None,
) -> dict[str, Any]:
    """Change the selling price of ONE product variant. Two steps: the first call (without
    confirm_token) checks the change and returns a preview (old price, new price, % change)
    and a confirm_token; nothing changes until you call again with the same arguments and
    that confirm_token, after the user agrees. Changes above the server's maximum % per
    step are refused. Find variant_id with search_products first.
    """
    tool = "update_product_price"
    s = state.get_settings()
    with tool_errors():
        try:
            require_writes_enabled(s)
            client = state.get_client()
            vgid = fmt.parse_gid(variant_id, "ProductVariant")
            if not vgid:
                raise SafetyError(
                    f"'{variant_id}' is not a product variant id. Use the variant_id from "
                    "search_products (it looks like gid://shopify/ProductVariant/123...)."
                )
            variant = (await client.graphql(q.GET_VARIANT, {"id": vgid})).get("productVariant")
            if not variant:
                raise ToolError(
                    f"Variant {variant_id} not found. Use search_products to find variant ids."
                )
            old = Decimal(str(variant["price"]))
            new = Decimal(str(new_price))
            pct = check_price_change(old, new, s.max_price_change_pct)
            new_s = str(new.quantize(Decimal("0.01")))
            args = {"variant_id": vgid, "new_price": new_s, "old_price": str(old)}
            label = f"{variant.get('displayName')} (SKU {variant.get('sku') or 'none'})"
            direction = "up" if new > old else "down"

            if not confirm_token:
                token, tid = state.get_tokens().issue(tool, args)
                audit.record(s.audit_log_path, tool=tool, event="preview", token_id=tid, **args)
                return _needs_confirmation(
                    f"Change price of {label} from {old} to {new_s} ({direction} {pct}%).",
                    token,
                    s.confirm_token_ttl_seconds,
                    variant=label,
                    old_price=str(old),
                    new_price=new_s,
                    change_pct=str(pct),
                )

            verified = state.get_tokens().verify_and_consume(tool, confirm_token, args)
            audit.record(
                s.audit_log_path, tool=tool, event="confirmed", token_id=verified.token_id, **args
            )
            data = await client.graphql(
                q.UPDATE_VARIANT_PRICE,
                {"productId": variant["product"]["id"], "variants": [{"id": vgid, "price": new_s}]},
            )
            res = data["productVariantsBulkUpdate"]
            if res["userErrors"]:
                msgs = "; ".join(e["message"] for e in res["userErrors"])
                audit.record(
                    s.audit_log_path,
                    tool=tool,
                    event="error",
                    token_id=verified.token_id,
                    error=msgs,
                    **args,
                )
                raise ToolError(f"Shopify rejected the price change: {msgs}. Nothing changed.")
            updated = res["productVariants"][0]["price"]
            audit.record(
                s.audit_log_path,
                tool=tool,
                event="success",
                token_id=verified.token_id,
                price_now=updated,
                **args,
            )
            return {
                "status": "done",
                "variant": label,
                "old_price": str(old),
                "new_price": updated,
                "message": f"Price of {label} changed from {old} to {updated}.",
            }
        except SafetyError as exc:
            audit.record(
                s.audit_log_path,
                tool=tool,
                event="refused",
                variant_id=variant_id,
                new_price=str(new_price),
                reason=str(exc),
            )
            raise
        except ShopifyError as exc:
            audit.record(
                s.audit_log_path,
                tool=tool,
                event="error",
                variant_id=variant_id,
                new_price=str(new_price),
                error=exc.message,
            )
            raise


# ---------------------------------------------------------------- create_refund


class RefundItem(BaseModel):
    line_item_id: str = Field(
        max_length=80, description="line_item_id from get_order (gid://shopify/LineItem/...)."
    )
    quantity: int = Field(ge=1, le=1000, description="How many units of this line to refund.")


def _resolve_items(node: dict[str, Any], requested: list[RefundItem] | None) -> list[dict]:
    """Validate requested items against the order. None = everything still refundable."""
    lines = {li["id"]: li for li in (node.get("lineItems") or {}).get("nodes") or []}
    if requested is None:
        return [
            {"id": li["id"], "name": li.get("name"), "quantity": li["refundableQuantity"]}
            for li in lines.values()
            if (li.get("refundableQuantity") or 0) > 0
        ]
    merged: dict[str, int] = {}
    for item in requested:
        lid = fmt.parse_gid(item.line_item_id, "LineItem")
        if not lid or lid not in lines:
            raise SafetyError(
                f"Line item {item.line_item_id} is not part of order {node['name']}. "
                "Use the line_item_id values from get_order."
            )
        merged[lid] = merged.get(lid, 0) + item.quantity
    out = []
    for lid, qty in merged.items():
        li = lines[lid]
        available = li.get("refundableQuantity") or 0
        if qty > available:
            raise SafetyError(
                f"Can't refund {qty} x {li.get('name')}: only {available} can still be "
                "refunded on this order."
            )
        out.append({"id": lid, "name": li.get("name"), "quantity": qty})
    return out


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
    )
)
async def create_refund(
    order: Annotated[
        str,
        Field(min_length=1, max_length=80, description="Order name like '#1001', or order id."),
    ],
    line_items: Annotated[
        list[RefundItem] | None,
        Field(
            max_length=50,
            description="Items to refund. Leave empty to refund everything still refundable.",
        ),
    ] = None,
    include_shipping: Annotated[
        bool, Field(description="Also refund the shipping charge.")
    ] = False,
    reason: Annotated[
        str | None, Field(max_length=250, description="Short reason, saved on the refund.")
    ] = None,
    notify_customer: Annotated[
        bool, Field(description="Email the customer a refund notification.")
    ] = False,
    confirm_token: ConfirmToken = None,
) -> dict[str, Any]:
    """Refund money to the customer for an order (whole order or chosen line items) back to
    the original payment method. Two steps: the first call (without confirm_token) works out
    the exact refund amount with Shopify and returns a preview plus a confirm_token; nothing
    is refunded until you call again with the same arguments and that confirm_token, after
    the user agrees. Refunds above the server's limit are refused and must be done in the
    Shopify admin. If the user already named the order (and the line item ids for a partial
    refund), call this tool directly: the preview is the check. Only call get_order first
    when you need to find line item ids or refundable quantities. Items are not restocked.
    """
    tool = "create_refund"
    s = state.get_settings()
    with tool_errors():
        try:
            require_writes_enabled(s)
            client = state.get_client()
            node = await fetch_order(client, order)
            if node.get("refundable") is False:
                raise SafetyError(
                    f"Order {node['name']} has nothing left to refund "
                    f"(already refunded: {fmt.money(node.get('totalRefundedSet'))})."
                )
            items = _resolve_items(node, line_items)
            if not items and not include_shipping:
                raise SafetyError(f"Nothing to refund on order {node['name']}.")

            refund_items = [
                {"lineItemId": i["id"], "quantity": i["quantity"], "restockType": "NO_RESTOCK"}
                for i in items
            ]
            sugg_data = await client.graphql(
                q.SUGGEST_REFUND,
                {"id": node["id"], "items": refund_items, "shipping": include_shipping},
            )
            suggestion = (sugg_data.get("order") or {}).get("suggestedRefund") or {}
            amount = fmt.money_amount(suggestion.get("amountSet")) or Decimal("0")
            currency = (
                (suggestion.get("amountSet") or {}).get("shopMoney", {}).get("currencyCode", "")
            )
            if amount <= 0:
                raise SafetyError(
                    f"Shopify calculates 0 {currency} to refund for that selection on "
                    f"{node['name']}. Nothing to do."
                )
            check_refund_limit(amount, s.refund_limit, currency)

            amount_s = str(amount.quantize(Decimal("0.01")))
            args = {
                "order_id": node["id"],
                "order": node["name"],
                "items": sorted((i["id"], i["quantity"]) for i in items),
                "include_shipping": include_shipping,
                "notify_customer": notify_customer,
                "reason": reason or "",
                "amount": amount_s,
            }
            summary = ", ".join(f"{i['quantity']} x {i['name']}" for i in items) or "no items"
            preview = (
                f"Refund {amount_s} {currency} on order {node['name']} ({summary}"
                f"{' + shipping' if include_shipping else ''}) to the original payment method. "
                f"Customer {'WILL' if notify_customer else 'will NOT'} be emailed. "
                "Items will not be restocked."
            )

            if not confirm_token:
                token, tid = state.get_tokens().issue(tool, args)
                audit.record(s.audit_log_path, tool=tool, event="preview", token_id=tid, **args)
                return _needs_confirmation(
                    preview,
                    token,
                    s.confirm_token_ttl_seconds,
                    order=node["name"],
                    amount=f"{amount_s} {currency}",
                    items=[{"name": i["name"], "quantity": i["quantity"]} for i in items],
                    refund_limit=f"{s.refund_limit} {currency}",
                )

            verified = state.get_tokens().verify_and_consume(tool, confirm_token, args)
            audit.record(
                s.audit_log_path, tool=tool, event="confirmed", token_id=verified.token_id, **args
            )
            transactions = []
            for t in suggestion.get("suggestedTransactions") or []:
                t_amount = fmt.money_amount(t.get("amountSet"))
                if not t_amount or t_amount <= 0:
                    continue
                tx = {
                    "orderId": node["id"],
                    "amount": str(t_amount),
                    "gateway": t.get("gateway"),
                    "kind": "REFUND",
                }
                if t.get("parentTransaction"):
                    tx["parentId"] = t["parentTransaction"]["id"]
                transactions.append(tx)
            refund_input: dict[str, Any] = {
                "orderId": node["id"],
                "refundLineItems": refund_items,
                "transactions": transactions,
                "notify": notify_customer,
            }
            if include_shipping:
                refund_input["shipping"] = {"fullRefund": True}
            if reason:
                refund_input["note"] = reason
            data = await client.graphql(
                q.REFUND_CREATE,
                {"input": refund_input, "key": f"storehand-refund-{verified.token_id}"},
            )
            res = data["refundCreate"]
            if res["userErrors"]:
                msgs = "; ".join(e["message"] for e in res["userErrors"])
                audit.record(
                    s.audit_log_path,
                    tool=tool,
                    event="error",
                    token_id=verified.token_id,
                    error=msgs,
                    **args,
                )
                raise ToolError(f"Shopify rejected the refund: {msgs}. Nothing was refunded.")
            refunded = fmt.money((res.get("refund") or {}).get("totalRefundedSet"))
            refund_id = (res.get("refund") or {}).get("id")
            status = ((res.get("order") or {}).get("displayFinancialStatus") or "").lower()
            audit.record(
                s.audit_log_path,
                tool=tool,
                event="success",
                token_id=verified.token_id,
                refund_id=refund_id,
                refunded=refunded,
                **args,
            )
            return {
                "status": "done",
                "order": node["name"],
                "refunded": refunded,
                "refund_id": refund_id,
                "order_payment_status": status or None,
                "message": f"Refunded {refunded} on order {node['name']}.",
            }
        except SafetyError as exc:
            audit.record(s.audit_log_path, tool=tool, event="refused", order=order, reason=str(exc))
            raise
        except ShopifyError as exc:
            audit.record(s.audit_log_path, tool=tool, event="error", order=order, error=exc.message)
            raise
