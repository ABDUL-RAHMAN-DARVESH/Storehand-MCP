"""Fill your DEV store with realistic test data: products with stock, and paid orders
of different ages and states (some delayed, one with a damage complaint).

    uv run python scripts/seed_store.py              # products + orders
    uv run python scripts/seed_store.py --products   # products only

Safe to re-run: products are upserted by handle; orders are skipped if seeded
orders (tag 'storehand-seed') already exist. --reseed-orders deletes ONLY orders
tagged 'storehand-seed' and creates them again. Dev stores allow 5 new orders per
minute, so the order step paces itself (about 3 minutes).

Only run this against a development store.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from storehand_mcp.config import Settings
from storehand_mcp.shopify import ShopifyClient, ShopifyError
from storehand_mcp.shopify import queries as q

SEED_TAG = "storehand-seed"
ORDER_PACING_S = 13  # 5 orders/minute limit on dev stores

# (handle, title, vendor, type, option name, [(option value, sku, price, stock)])
PRODUCTS = [
    (
        "sh-cotton-tee",
        "Cotton Tee",
        "Storehand Basics",
        "T-Shirts",
        "Size",
        [("S", "TEE-S", "799.00", 40), ("M", "TEE-M", "799.00", 3), ("L", "TEE-L", "799.00", 0)],
    ),
    (
        "sh-denim-jacket",
        "Denim Jacket",
        "Storehand Basics",
        "Jackets",
        "Size",
        [("M", "DJ-M", "3499.00", 8), ("L", "DJ-L", "3499.00", 2)],
    ),
    (
        "sh-running-shoes",
        "Running Shoes",
        "Stride",
        "Shoes",
        "Size",
        [
            ("8", "RUN-8", "4999.00", 12),
            ("9", "RUN-9", "4999.00", 4),
            ("10", "RUN-10", "4999.00", 15),
        ],
    ),
    (
        "sh-leather-wallet",
        "Leather Wallet",
        "Hide & Co",
        "Accessories",
        "Colour",
        [("Brown", "WAL-BRN", "1299.00", 25), ("Black", "WAL-BLK", "1299.00", 1)],
    ),
    (
        "sh-ceramic-mug",
        "Ceramic Mug",
        "Kiln",
        "Home",
        "Colour",
        [("White", "MUG-WHT", "449.00", 60), ("Blue", "MUG-BLU", "449.00", 5)],
    ),
    (
        "sh-yoga-mat",
        "Yoga Mat",
        "Stride",
        "Fitness",
        "Thickness",
        [("4mm", "YOGA-4", "1899.00", 9), ("6mm", "YOGA-6", "2299.00", 0)],
    ),
    (
        "sh-steel-bottle",
        "Steel Water Bottle",
        "Kiln",
        "Home",
        "Size",
        [("750ml", "BOT-750", "899.00", 30)],
    ),
    (
        "sh-silk-scarf",
        "Silk Scarf",
        "Hide & Co",
        "Accessories",
        "Colour",
        [("Red", "SCF-RED", "2499.00", 6), ("Green", "SCF-GRN", "2499.00", 2)],
    ),
]

CUSTOMERS = [
    ("Priya", "Sharma"),
    ("Rahul", "Verma"),
    ("Ananya", "Iyer"),
    ("Arjun", "Mehta"),
    ("Sneha", "Reddy"),
    ("Vikram", "Singh"),
    ("Kavya", "Nair"),
    ("Rohan", "Gupta"),
]

# (customer idx, [(sku, qty)], days ago, fulfilled?, note, tags)
ORDERS = [
    (
        0,
        [("TEE-M", 2)],
        9,
        False,
        "Item arrived damaged - the print is torn. Please refund.",
        ["complaint"],
    ),
    (1, [("RUN-9", 1)], 8, False, "Where is my order? It has been over a week.", ["complaint"]),
    (2, [("WAL-BRN", 1), ("MUG-WHT", 2)], 7, False, None, []),
    (3, [("DJ-L", 1)], 6, False, "Please ship fast, it is a gift.", []),
    (4, [("YOGA-4", 1)], 3, False, None, []),
    (5, [("BOT-750", 3)], 2, False, None, ["wholesale"]),
    (6, [("SCF-RED", 1)], 1, False, None, []),
    (7, [("TEE-S", 1), ("MUG-BLU", 1)], 0, False, None, []),
    (0, [("RUN-8", 1)], 12, True, "Shoes are too small, can I get a refund?", ["complaint"]),
    (2, [("DJ-M", 2)], 15, True, None, ["vip"]),
    (3, [("WAL-BLK", 1)], 20, True, "Great wallet, thanks!", []),
    (5, [("SCF-GRN", 1), ("TEE-L", 1)], 25, True, None, []),
]


def product_input(spec: tuple, location_id: str | None) -> dict:
    handle, title, vendor, ptype, option, variants = spec
    out_variants = []
    for value, sku, price, stock in variants:
        v: dict = {
            "optionValues": [{"optionName": option, "name": value}],
            "sku": sku,
            "price": price,
            "inventoryItem": {"tracked": True},
        }
        if location_id:
            v["inventoryQuantities"] = [
                {"locationId": location_id, "name": "available", "quantity": stock}
            ]
        out_variants.append(v)
    return {
        "handle": handle,
        "title": title,
        "vendor": vendor,
        "productType": ptype,
        "status": "ACTIVE",
        "tags": [SEED_TAG],
        "productOptions": [{"name": option, "values": [{"name": v[0]} for v in variants]}],
        "variants": out_variants,
    }


async def seed_products(client: ShopifyClient) -> dict[str, dict]:
    loc = (await client.graphql(q.PRIMARY_LOCATION)).get("location")
    location_id = loc["id"] if loc else None
    print(f"primary location: {location_id or '(none found)'}")
    by_sku: dict[str, dict] = {}
    for spec in PRODUCTS:
        data = await client.graphql(
            q.PRODUCT_SET,
            {"input": product_input(spec, location_id), "identifier": {"handle": spec[0]}},
        )
        res = data["productSet"]
        if res["userErrors"]:
            print(f"[FAIL] {spec[1]}: {res['userErrors']}")
            continue
        variants = res["product"]["variants"]["nodes"]
        for v in variants:
            by_sku[v["sku"]] = {"id": v["id"], "price": v["price"], "title": spec[1]}
        print(f"[ OK ] product {spec[1]} ({len(variants)} variants)")
    return by_sku


async def seeded_orders_exist(client: ShopifyClient) -> bool:
    data = await client.graphql(
        q.SEARCH_ORDERS, {"first": 1, "query": f"tag:{SEED_TAG}", "sortKey": "PROCESSED_AT"}
    )
    return bool(data["orders"]["nodes"])


async def delete_seeded_orders(client: ShopifyClient) -> bool:
    """Delete only orders tagged storehand-seed (created by this script).

    Collects every matching order first (search results lag behind deletes), then
    deletes each one. An order that is already gone counts as deleted.
    Returns False if any delete really failed.
    """
    targets, cursor = [], None
    while True:
        data = await client.graphql(
            q.SEARCH_ORDERS,
            {"first": 25, "after": cursor, "query": f"tag:{SEED_TAG}", "sortKey": "PROCESSED_AT"},
        )
        conn = data["orders"]
        targets += [n for n in conn["nodes"] if SEED_TAG in (n.get("tags") or [])]
        if not conn["pageInfo"]["hasNextPage"]:
            break
        cursor = conn["pageInfo"]["endCursor"]

    for n in targets:
        res = (await client.graphql(q.ORDER_DELETE, {"id": n["id"]}))["orderDelete"]
        errors = res["userErrors"]
        if errors and all("does not exist" in e["message"] for e in errors):
            print(f"[ OK ] {n['name']} already deleted")
        elif errors:
            print(f"[FAIL] delete {n['name']}: {errors}")
            return False
        else:
            print(f"[ OK ] deleted seeded order {n['name']}")
    print(f"deleted {len(targets)} seeded orders; waiting for the search index")
    await asyncio.sleep(5)
    return True


async def seed_orders(client: ShopifyClient, by_sku: dict[str, dict], currency: str) -> None:
    now = datetime.now(UTC)
    for i, (cust, items, days, fulfilled, note, tags) in enumerate(ORDERS):
        first, last = CUSTOMERS[cust]
        email = f"{first.lower()}.{last.lower()}@example.com"
        line_items, total = [], Decimal("0")
        for sku, qty in items:
            v = by_sku[sku]
            line_items.append({"variantId": v["id"], "quantity": qty})
            total += Decimal(v["price"]) * qty
        order = {
            "lineItems": line_items,
            "customer": {"toUpsert": {"email": email, "firstName": first, "lastName": last}},
            "email": email,
            "processedAt": (now - timedelta(days=days, hours=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "financialStatus": "PAID",
            "test": True,
            "tags": [SEED_TAG, *tags],
            "transactions": [
                {
                    "kind": "SALE",
                    "status": "SUCCESS",
                    "gateway": "bogus",
                    "test": True,
                    # The test gateway reads the reference's last digit: 1 = exception,
                    # 2 = error, anything else = success. Refunds need a reference.
                    "authorizationCode": f"{424200 + i}0",
                    "amountSet": {"shopMoney": {"amount": str(total), "currencyCode": currency}},
                }
            ],
        }
        if note:
            order["note"] = note
        if fulfilled:
            order["fulfillmentStatus"] = "FULFILLED"
        data = await client.graphql(
            q.ORDER_CREATE,
            {
                "order": order,
                "options": {
                    "inventoryBehaviour": "DECREMENT_IGNORING_POLICY",
                    "sendReceipt": False,
                    "sendFulfillmentReceipt": False,
                },
            },
        )
        res = data["orderCreate"]
        if res["userErrors"]:
            print(f"[FAIL] order {i + 1}: {res['userErrors']}")
        else:
            print(f"[ OK ] order {res['order']['name']} ({days}d ago, {total} {currency})")
        if i < len(ORDERS) - 1:
            await asyncio.sleep(ORDER_PACING_S)


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--products", action="store_true", help="seed products only")
    parser.add_argument(
        "--reseed-orders",
        action="store_true",
        help="delete orders tagged storehand-seed, then create them again",
    )
    args = parser.parse_args()
    try:
        async with ShopifyClient(Settings()) as client:
            shop = (await client.graphql(q.SHOP_INFO))["shop"]
            print(f"seeding '{shop['name']}' ({shop['myshopifyDomain']})")
            by_sku = await seed_products(client)
            if args.products:
                return 0
            if args.reseed_orders:
                if not await delete_seeded_orders(client):
                    print("[FAIL] not creating new orders because a delete failed")
                    return 1
            elif await seeded_orders_exist(client):
                print("seeded orders already exist; skipping orders")
                return 0
            missing = {s for _, items, *_ in ORDERS for s, _ in items} - by_sku.keys()
            if missing:
                print(f"[FAIL] missing variants for SKUs {sorted(missing)}; not creating orders")
                return 1
            await seed_orders(client, by_sku, shop["currencyCode"])
    except ShopifyError as exc:
        print(f"[FAIL] {exc.message}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
