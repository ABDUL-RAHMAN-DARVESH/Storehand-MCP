"""Validate every GraphQL operation in storehand_mcp.shopify.queries against the
live Admin API schema of your store (pinned version from .env).

    uv run python scripts/validate_queries.py            # uses cached schema if present
    uv run python scripts/validate_queries.py --refresh  # re-download the schema

The schema is cached in .schema_cache/ (git-ignored). No secrets are printed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from graphql import build_client_schema, get_introspection_query, parse, validate

from storehand_mcp.config import Settings
from storehand_mcp.shopify import ShopifyClient, ShopifyError
from storehand_mcp.shopify.queries import ALL_OPERATIONS

CACHE_DIR = Path(".schema_cache")


async def load_schema(settings: Settings, refresh: bool) -> dict:
    path = CACHE_DIR / f"admin-{settings.shopify_api_version}.json"
    if path.exists() and not refresh:
        return json.loads(path.read_text(encoding="utf-8"))
    async with ShopifyClient(settings) as client:
        data = await client.graphql(get_introspection_query(descriptions=False))
    CACHE_DIR.mkdir(exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    print(f"downloaded schema {settings.shopify_api_version} -> {path}")
    return data


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    settings = Settings()
    try:
        introspection = await load_schema(settings, args.refresh)
    except ShopifyError as exc:
        print(f"[FAIL] {exc.message}")
        return 1
    schema = build_client_schema(introspection)
    # Shopify's schema has spec-lenient deprecations on interface fields, which
    # graphql-core's strict schema check rejects. Skip that check; we only need
    # to validate our documents against the types.
    schema._validation_errors = []  # noqa: SLF001

    failures = 0
    for name, source in sorted(ALL_OPERATIONS.items()):
        errors = validate(schema, parse(source))
        if errors:
            failures += 1
            print(f"[FAIL] {name}")
            for e in errors:
                print(f"         {e.message}")
        else:
            print(f"[ OK ] {name}")
    print(f"\n{len(ALL_OPERATIONS) - failures}/{len(ALL_OPERATIONS)} operations valid")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
