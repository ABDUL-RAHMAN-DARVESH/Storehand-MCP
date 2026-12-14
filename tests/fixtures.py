"""Shopify-shaped test data (matches the 2026-10 fields our queries select)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta


def bag(amount: str, currency: str = "INR") -> dict:
    return {"shopMoney": {"amount": amount, "currencyCode": currency}}


def iso_days_ago(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days, minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")


def order_summary(num: int, days: int, *, fin="PAID", ful="UNFULFILLED", total="1598.0"):
    return {
        "id": f"gid://shopify/Order/{5000000000 + num}",
        "name": f"#{num}",
        "createdAt": iso_days_ago(0),
        "processedAt": iso_days_ago(days),
        "displayFinancialStatus": fin,
        "displayFulfillmentStatus": ful,
        "currentTotalPriceSet": bag(total),
        "tags": [],
        "cancelledAt": None,
    }


def orders_page(nodes: list[dict], next_cursor: str | None = None) -> dict:
    return {
        "orders": {
            "pageInfo": {"hasNextPage": next_cursor is not None, "endCursor": next_cursor},
            "nodes": nodes,
        }
    }


def order_detail(num: int = 1001, days: int = 9, *, refundable_qty: int = 2) -> dict:
    return {
        **order_summary(num, days),
        "closed": False,
        "note": "Item arrived damaged - the print is torn.",
        "refundable": True,
        "totalRefundedSet": bag("0.0"),
        "lineItems": {
            "nodes": [
                {
                    "id": "gid://shopify/LineItem/111",
                    "name": "Cotton Tee - M",
                    "sku": "TEE-M",
                    "quantity": 2,
                    "refundableQuantity": refundable_qty,
                    "originalUnitPriceSet": bag("799.0"),
                }
            ]
        },
    }


def variant(sku: str, qty: int | None, *, title: str = "Cotton Tee", price: str = "799.00"):
    return {
        "id": f"gid://shopify/ProductVariant/{abs(hash(sku)) % 10**10}",
        "title": sku.split("-")[-1],
        "displayName": f"{title} - {sku.split('-')[-1]}",
        "sku": sku,
        "price": price,
        "inventoryQuantity": qty,
        "product": {"id": "gid://shopify/Product/42", "title": title, "status": "ACTIVE"},
        "inventoryItem": {"tracked": True},
    }


def variants_page(nodes: list[dict], next_cursor: str | None = None) -> dict:
    return {
        "productVariants": {
            "pageInfo": {"hasNextPage": next_cursor is not None, "endCursor": next_cursor},
            "nodes": nodes,
        }
    }


def product(title: str = "Cotton Tee", *, tracks: bool = True) -> dict:
    return {
        "id": "gid://shopify/Product/42",
        "title": title,
        "status": "ACTIVE",
        "vendor": "Storehand Basics",
        "productType": "T-Shirts",
        "totalInventory": 41,
        "tracksInventory": tracks,
        "variants": {
            "nodes": [
                {
                    "id": "gid://shopify/ProductVariant/1",
                    "title": "S",
                    "sku": "TEE-S",
                    "price": "799.00",
                    "inventoryQuantity": 40,
                },
            ]
        },
    }
