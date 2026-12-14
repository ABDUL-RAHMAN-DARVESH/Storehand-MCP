# storehand-mcp

**An unofficial MCP server for Shopify stores, built with safety in mind.** It lets a store owner ask an AI app such as Claude Desktop questions like *"Which orders are more than 5 days late? Refund the damaged one."* The server enforces confirmation steps, refund limits and an audit log in its own code, so no prompt can bypass them.

<!-- mcp-name: io.github.ABDUL-RAHMAN-DARVESH/storehand-mcp -->

> Not affiliated with or endorsed by Shopify. Use it with a development store first.

| | |
|---|---|
| **Tools** | `search_orders` · `get_order` · `check_inventory` · `search_products` · `update_product_price` · `create_refund` |
| **Resources** | `store://policies` · `store://reports/low-stock` |
| **Prompts** | `daily_sales_summary` · `find_unhappy_customers` |
| **Stack** | Python 3.11+, official [`mcp`](https://pypi.org/project/mcp/) SDK v2, `httpx`, Shopify GraphQL Admin API **2026-10** |
| **Quality** | 122 unit tests (93% coverage), a live check against a real dev store, a 50-case tool-selection eval |

---

## Why this one is different

Wrapping a few API calls in MCP is easy. Making that safe to hand to an AI is harder. This project focuses on the second part:

- **Two-step writes.** Calling `create_refund` or `update_product_price` without a token only *previews* the change ("Refund 1598.00 INR on #1015 (2 x Cotton Tee - M)…") and returns a `confirm_token`. Only a second call with the same arguments and that token runs the change. The token is an HMAC bound to the exact arguments and the current store data, expires after 5 minutes and works once. If the price or refundable amount changes between preview and confirm, the token is rejected.
- **Hard limits in config.** `REFUND_LIMIT` (default 5,000 in the shop's currency) and `MAX_PRICE_CHANGE_PCT` (default 50%) are checked in code. Above the limit, no token is issued.
- **Read-only by default.** Write tools stay disabled until `STOREHAND_ENABLE_WRITES=true`.
- **No double refunds.** Each refund uses Shopify's `@idempotent` directive with a key taken from the confirm token, so retries can't refund twice.
- **Audit log.** Every write attempt (preview, refused, confirmed, success, error) is appended as JSONL. It contains no secrets and no customer names or emails.
- **Secrets stay server-side.** The token from the client credentials grant lives in memory, refreshes before it expires, and never appears in logs, errors or tool output.
- **Model-friendly responses.** Results are compact summaries, not raw JSON. They are paginated with `next_cursor`, and every error says what to try next ("Order #9999 not found. Use search_orders to find the right order name.").
- **Rate limits handled.** The client reads Shopify's cost-based `throttleStatus`, slows down before the bucket empties, and retries `THROTTLED`, 429, 5xx and network errors with backoff.
- **Every query checked against the live schema.** `scripts/validate_queries.py` validates every GraphQL operation against your store's 2026-10 schema.

## Setup (about 15 minutes, free)

Everything here is free: Shopify Partner organization, development store, custom app, test payments.

### 1. Shopify: dev store and app
1. Create a free **Partner organization** at [dev.shopify.com/dashboard](https://dev.shopify.com/dashboard/). On the "main focus" question, pick "Build apps".
2. **Stores → Create store → Dev**, plan **Basic**. Set the currency in the store admin under **Settings → General** before you create any orders.
3. In the store admin: **Settings → Payments → (for testing) Bogus Gateway / Test payment gateway → Activate**.
4. **Apps → Create app → Start from Dev Dashboard**, named e.g. `storehand`.
5. **Versions → New version**:
   - App URL: `https://shopify.dev/apps/default-app-home`
   - Redirect URLs: leave empty.
   - Scopes:
     ```
     read_orders, write_orders, read_products, write_products, read_inventory, read_customers, read_legal_policies
     ```
   - Then **Release**.
6. **Settings → Access requests → Protected customer data → Manage**: request **Name** and **Email**, with the reasons *Customer service* and *Store management*. Custom apps don't need review.
7. **Overview → Installs → Test app / Install app**, then choose your dev store.
8. Copy the **Client ID** and **Client secret** from the app's **Settings**.

| Scope | Used for |
|---|---|
| `read_orders` / `write_orders` | order search and details / refunds |
| `read_products` / `write_products` | products and variants / price changes |
| `read_inventory` | stock levels |
| `read_customers` | customer names on orders (optional; hidden without it) |
| `read_legal_policies` | the `store://policies` resource (optional) |
| `read_all_orders` | orders older than 60 days (optional) |

The token comes from the **client credentials grant**. It only works when the app and the store belong to the same Dev Dashboard organization.

### 2. Install and configure
```bash
git clone https://github.com/ABDUL-RAHMAN-DARVESH/Storehand-MCP && cd Storehand-MCP
uv sync
cp .env.example .env        # then fill in SHOPIFY_STORE, SHOPIFY_CLIENT_ID, SHOPIFY_CLIENT_SECRET
uv run python scripts/live_check.py          # connection + read-only checks
uv run python scripts/seed_store.py          # optional: test products and paid orders (dev stores only)
```

### 3. Connect Claude Desktop
Edit `claude_desktop_config.json`:
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`
- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`

**From source** (reads your `.env`):
```json
{
  "mcpServers": {
    "storehand": {
      "command": "uv",
      "args": ["--directory", "D:\\path\\to\\storehand-mcp", "run", "storehand-mcp"]
    }
  }
}
```

**From PyPI**, once published:
```json
{
  "mcpServers": {
    "storehand": {
      "command": "uvx",
      "args": ["storehand-mcp"],
      "env": {
        "SHOPIFY_STORE": "your-store",
        "SHOPIFY_CLIENT_ID": "…",
        "SHOPIFY_CLIENT_SECRET": "…",
        "STOREHAND_ENABLE_WRITES": "false"
      }
    }
  }
}
```
The secret is stored as plain text in this file, so keep the file private. Restart Claude Desktop after editing. You can also try the server with [MCP Inspector](https://github.com/modelcontextprotocol/inspector): `npx @modelcontextprotocol/inspector uv run storehand-mcp` (needs Node 22.19+).

### Configuration
| Variable | Default | Meaning |
|---|---|---|
| `SHOPIFY_STORE` | (none) | store subdomain (`my-store` for my-store.myshopify.com) |
| `SHOPIFY_CLIENT_ID`, `SHOPIFY_CLIENT_SECRET` | (none) | from the app's Settings in the Dev Dashboard |
| `SHOPIFY_API_VERSION` | `2026-10` | pinned Admin API version |
| `STOREHAND_ENABLE_WRITES` | `false` | enables `update_product_price` and `create_refund` |
| `REFUND_LIMIT` | `5000` | largest refund in shop currency; above it, use the admin |
| `MAX_PRICE_CHANGE_PCT` | `50` | largest price change per step |
| `CONFIRM_TOKEN_TTL_SECONDS` | `300` | confirmation window |
| `AUDIT_LOG_PATH` | `~/.storehand/audit.log.jsonl` | where write attempts are logged |
| `LOW_STOCK_THRESHOLD` | `5` | "low stock" cut-off |

## What a conversation looks like

> **You:** Which orders haven't shipped in more than 5 days?
> **Claude** → `search_orders(fulfillment_status="unfulfilled", older_than_days=5)`
> **Claude:** 4 orders: #1018 (6 days), #1017 (7), #1016 (8), #1015 (9). #1015 has a note: *"Item arrived damaged."*
>
> **You:** Refund the damaged one.
> **Claude** → `create_refund(order="#1015")` → *preview: "Refund 1598.00 INR on order #1015 (2 x Cotton Tee - M)… Customer will NOT be emailed."*
> **Claude:** Shall I go ahead?
> **You:** Yes.
> **Claude** → `create_refund(order="#1015", confirm_token="…")` → *Refunded 1598.00 INR.*

See [scripts/demo.md](scripts/demo.md) for a full demo script.

## Testing

```bash
uv run pytest --cov=storehand_mcp                     # 124 unit tests, mocked Shopify, no secrets needed
uv run python scripts/validate_queries.py             # every GraphQL operation vs the live 2026-10 schema
uv run python scripts/live_check.py                   # read tools + MCP end-to-end on your dev store
uv run python scripts/live_check.py --write           # also a real price change, then revert
uv run python scripts/live_check.py --refund "#1025"  # also a real refund (dev store only!)
```

The unit tests cover token refresh, throttling and retries, pagination, every tool's output, helpful errors, and every safety rule: missing, expired, reused, forged or mismatched tokens, over-limit refunds, disabled writes, store data changed since the preview, and audit-log scrubbing. They also run the server through the MCP SDK's in-process client. CI runs them on Python 3.11 and 3.13.

## Evaluation: does the model pick the right tool?

`evals/requests.jsonl` holds 50 realistic store-owner requests, each labelled with the tool(s) that would be a correct first step and, where it matters, the key arguments. 5 requests should get **no** tool: off-topic, impossible or too vague. `evals/run_eval.py` sends each request to an LLM together with the server's **real** tool schemas (read over MCP) and scores the first tool call. Tools are never executed.

```bash
uv run --extra eval python -m evals.run_eval      # needs GEMINI_API_KEY + GEMINI_MODEL (free tier works)
```

<!-- EVAL_RESULTS -->
**Results** (temperature 0; arguments are checked when the model picks the case's main tool):

| Run | Correct tool | Correct arguments | Misses |
|---|---|---|---|
| gemini-3.5-flash-lite, before the fix | 49/50 (98%) | 37/37 | refund → `get_order` (1) |
| gemini-3.5-flash-lite, after the fix | **50/50 (100%)** | **39/39** | none |
| gemini-3.8-flash, after the fix (in progress) | 21/21 so far | 21/21 | none |

**What the eval caught:** the `create_refund` description told the model to *"call get_order first"*, so for "Refund 1 unit of line item … on order #1015" the model looked the order up instead of refunding, even though the user had given everything needed. The description now says to call `get_order` first only when line item ids are unknown, since the refund preview is the check. That fixed case #43, and two other refund requests moved from the acceptable `get_order` detour to the direct tool, so 2 more argument checks were run and passed. Raw results are saved in `evals/results/`, which is git-ignored.

Free-tier note: some Gemini models allow only about 20 requests a day. When the quota runs out, the script stops, saves its progress and prints a `--resume` command for the next day.

## Privacy and data

- The server reads order, product and inventory data **only when a tool is called**, and returns it to your AI client.
- Customer data is limited to **name and email** on orders, used only to show the store owner. Phone numbers and addresses are never requested.
- The server **stores no customer data**. The audit log holds order and line-item IDs, amounts and outcomes, but no names or emails. Secrets are never logged.
- All Shopify traffic is HTTPS.

## Project layout
```
src/storehand_mcp/
  server.py          entry point (stdio)
  app.py             MCPServer instance, shared state, error mapping
  config.py          settings from env (secrets as SecretStr)
  shopify/client.py  token manager, GraphQL client, throttling and retries
  shopify/queries.py every GraphQL operation in one place
  tools/read.py      search_orders, get_order, check_inventory, search_products
  tools/write.py     update_product_price, create_refund
  safety.py          confirm tokens, limits
  audit.py           JSONL audit log
  resources.py       store://policies, store://reports/low-stock
  prompts.py         daily_sales_summary, find_unhappy_customers
tests/               unit tests (mocked Shopify)
scripts/             live_check, seed_store, validate_queries, demo.md
evals/               50 labelled requests + tool-selection eval
```

## Publishing (maintainers)

1. **Check:** `uv run ruff check . && uv run pytest`, then bump `version` in `pyproject.toml` and `src/storehand_mcp/__init__.py`.
2. **Build:** `uv build`. This creates `dist/*.whl` and `dist/*.tar.gz`. Test the wheel with `uvx --from dist/storehand_mcp-*.whl storehand-mcp`.
3. **TestPyPI first:** create a token at test.pypi.org, then run
   `uv publish --publish-url https://test.pypi.org/legacy/ --token <testpypi-token>`
   and try it with `uvx --index-url https://test.pypi.org/simple/ --index-strategy unsafe-best-match storehand-mcp`.
4. **PyPI:** `uv publish --token <pypi-token>`. Better still, set up [Trusted Publishing](https://docs.pypi.org/trusted-publishers/) from GitHub Actions so no token is needed.
5. **MCP Registry** (optional): publish to PyPI (the registry checks the README there), then:
   ```bash
   mcp-publisher login github
   mcp-publisher publish
   ```
   Install `mcp-publisher` from the [registry releases](https://github.com/modelcontextprotocol/registry/releases).

## Limitations
- Refunds go back to the original payment method and don't restock items. Returns, exchanges and store credit aren't supported.
- Only orders from the last 60 days are visible unless you add `read_all_orders`.
- Shopify's search index lags a few seconds behind brand-new orders.
- Stdio transport only. Remote HTTP hosting with OAuth is a possible next step.

## License
MIT
