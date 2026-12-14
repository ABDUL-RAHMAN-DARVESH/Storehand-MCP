# storehand-mcp: plan

An open-source MCP server that lets a store owner manage a Shopify store by chatting in an AI app (Claude Desktop, Cursor and others). It is unofficial and not affiliated with Shopify.

Stack: Python 3.11+, official `mcp` SDK (`>=2.3,<3`), `httpx`, Shopify GraphQL Admin API pinned to **2026-10**.

## Folder structure
```
pyproject.toml  README.md  PLAN.md  LICENSE  .env.example  .gitignore
src/storehand_mcp/
  server.py           MCPServer setup, registers tools/resources/prompts, main() entry point
  config.py           settings from env vars; secrets as SecretStr
  shopify/client.py   token manager, GraphQL calls, throttle and retry
  shopify/queries.py  every GraphQL query and mutation in one place
  tools/read.py       search_orders, get_order, check_inventory, search_products
  tools/write.py      update_product_price, create_refund
  safety.py           confirm tokens, limits, input validation
  audit.py            JSONL audit log
  formatting.py       compact summaries, money, cursors, error messages
  resources.py  prompts.py
tests/                unit tests + fixtures (mocked Shopify responses)
scripts/              live_check.py (your dev store), seed_store.py (test data)
evals/                requests.jsonl (50 cases), run_eval.py
```

## Shopify client
- Token: `POST https://{shop}.myshopify.com/admin/oauth/access_token`, form-encoded `grant_type=client_credentials`, `client_id`, `client_secret`. The token lasts 24 h (`expires_in`). It is cached in memory, refreshed 5 min before expiry, and refreshed once on a 401.
- GraphQL: `POST /admin/api/2026-10/graphql.json` with the `X-Shopify-Access-Token` header.
- Rate limits: the client reads `extensions.cost.throttleStatus` and waits when the bucket is low. It retries throttling, 429 (honours `Retry-After`), 5xx and network errors with exponential backoff and jitter, up to 4 attempts.
- Secrets live only in environment variables. They are never logged and never returned to the model.

## Tools and scopes
| Tool | GraphQL | Scope |
|---|---|---|
| `search_orders` | `orders(first, after, query, sortKey)` | `read_orders` |
| `get_order` | `order(id)` / `orders(query:"name:#1001")` | `read_orders` |
| `check_inventory` | `ProductVariant.inventoryQuantity`, `inventoryLevels.quantities(names:["available"])` | `read_products`, `read_inventory` |
| `search_products` | `products(first, after, query)` + variants | `read_products` |
| `update_product_price` | `productVariantsBulkUpdate(productId, variants)` | `write_products` |
| `create_refund` | `order.suggestedRefund(...)` then `refundCreate(input) @idempotent(key)` | `write_orders` |
| resources | `shop { shopPolicies }`, low-stock variants | `read_products`, `read_inventory` |

Optional: `read_all_orders` for orders older than 60 days. Customer data is limited to a display name. If that access is denied, the server degrades gracefully.

Responses are compact summaries, never raw JSON. `limit` defaults to 10 (max 25), with `next_cursor` for paging. Errors say what went wrong and what to try next.

## Safety design
1. **Write tools off by default** (`STOREHAND_ENABLE_WRITES=false`).
2. **Two-step confirmation.** The first call returns a preview and a `confirm_token`. A second call with that token executes. The token is an HMAC bound to the exact arguments, expires after 5 min and works once. It is enforced in server code, not in the prompt.
3. **Limits from config.** `REFUND_LIMIT=5000` in shop currency: above it, the server refuses and issues no token. `MAX_PRICE_CHANGE_PCT=50`, and the price must be greater than 0.
4. **Validation.** IDs, quantities and money (as Decimal) are checked, and a refund can't exceed the refundable amount.
5. **Idempotency.** The refund idempotency key comes from the confirm token, so a retry never refunds twice.
6. **Audit log.** Every write attempt and its outcome is appended to `audit.log.jsonl`. It never contains secrets.

## Test approach
- **Unit** (pytest + respx, mocked HTTP): token fetch and refresh, throttle and retry, tool formatting and pagination, error messages, and every safety rule (no token, expired, tampered, reused, over limit, writes disabled). Also a tool-listing check through the MCP SDK.
- **Live** (`scripts/live_check.py`): read tools against the dev store. `--write` changes a price and reverts it. `--refund <order>` is explicit only.
- **Eval** (`evals/run_eval.py`): 50 labelled store-owner requests. Gemini (free tier) gets the real tool schemas. The script reports tool-selection accuracy overall and per tool, and saves results as JSON for before/after comparison.
