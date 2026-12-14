# Demo script (about 3 minutes)

A short screen recording for a README, LinkedIn post or interview. It uses the seeded dev store (`scripts/seed_store.py`), so your order numbers may differ. Use the ones `search_orders` shows.

## Before recording
- `STOREHAND_ENABLE_WRITES=true` in `.env`, and Claude Desktop restarted.
- Run `uv run python scripts/live_check.py` to make sure the connection is green.
- Open Claude Desktop and check that the 🔌 tools menu lists **storehand** with 6 tools.
- Optional: keep `~/.storehand/audit.log.jsonl` open in a second window.

## Scene 1: finding the problem (read tools)
1. **You:** "Which orders haven't shipped in more than 5 days?"
   - Show the `search_orders` call with `fulfillment_status=unfulfilled, older_than_days=5`.
   - Point out: short summaries, ages in days, pagination.
2. **You:** "Which of those has a complaint?"
   - Claude calls `get_order` and reads the note on the oldest order: *"Item arrived damaged."*

## Scene 2: the safe refund (the key moment)
3. **You:** "Refund the damaged one."
   - Claude calls `create_refund` **without** a token and gets a preview: amount, items, "will NOT be emailed".
   - Point out: **nothing has happened yet.** The server will not refund without a confirmation token.
4. **You:** "Yes, go ahead."
   - Claude calls again with `confirm_token` and the refund is done.
   - Show the audit log: `preview` → `confirmed` → `success`.

## Scene 3: guardrails
5. **You:** "Refund order #1024 in full." (6998 INR, above the 5000 limit)
   - The server refuses with *"needs manual approval … Nothing was refunded."* No token is issued.
6. **You:** "Make the Cotton Tee 3x more expensive."
   - Refused: above the 50% per-change limit.

## Scene 4: stock (resources and prompts)
7. Attach the **Low-stock report** resource (📎 → storehand → Low-stock report): oversold and out-of-stock items are listed first.
8. Run the **Daily sales summary** prompt from the prompt menu.

## Closing line
"Every write needs a preview and a one-time token bound to the exact arguments. Limits live in config, not in the prompt, and everything is audited. Tool-selection accuracy is measured on a 50-case eval."
