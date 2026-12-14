"""Tests for the eval harness itself (no LLM calls)."""

from __future__ import annotations

from evals.run_eval import (
    NONE,
    Case,
    arg_matches,
    inline_refs,
    load_cases,
    run,
    score,
    server_tools,
    summarise,
)

TOOLS = {
    "search_orders",
    "get_order",
    "check_inventory",
    "search_products",
    "update_product_price",
    "create_refund",
    NONE,
}


def test_dataset_is_well_formed():
    cases = load_cases()
    assert len(cases) == 50
    assert sorted(c.id for c in cases) == list(range(1, 51))
    for c in cases:
        assert c.expected and set(c.expected) <= TOOLS, c.id
        assert c.request.strip()
    expected_primary = {c.expected[0] for c in cases}
    assert expected_primary == TOOLS  # every tool, plus "none", is covered


async def test_case_args_use_real_parameter_names():
    params = {t["name"]: set(t["parameters"]["properties"]) for t in await server_tools()}
    for c in load_cases():
        if c.args:
            assert set(c.args) <= params[c.expected[0]], (c.id, set(c.args) - params[c.expected[0]])


def test_arg_matching_rules():
    assert arg_matches("~cotton", "Cotton Tee")
    assert not arg_matches("~cotton", None)
    assert arg_matches(["fulfilled", "shipped"], "shipped")
    assert arg_matches(5, 5.0) and arg_matches(5, "5")
    assert arg_matches(True, True) and not arg_matches(True, 1)
    assert arg_matches("refunded", "REFUNDED")
    assert not arg_matches(7, 14)


def test_score_tool_and_args():
    case = Case(1, "orders", "late orders", ["search_orders"], {"older_than_days": 5})
    ok = score(case, "search_orders", {"older_than_days": 5, "limit": 10})
    assert ok.tool_ok and ok.args_ok
    bad_args = score(case, "search_orders", {"older_than_days": 3})
    assert bad_args.tool_ok and bad_args.args_ok is False
    wrong = score(case, "get_order", {})
    assert not wrong.tool_ok and wrong.args_checked is False


def test_alternative_tool_accepted_without_arg_check():
    case = Case(41, "refund", "refund #1015", ["create_refund", "get_order"], {"order": "~1015"})
    alt = score(case, "get_order", {"order": "#1015"})
    assert alt.tool_ok and alt.args_checked is False


def test_summary_and_confusions():
    cases = [
        Case(1, "orders", "a", ["search_orders"]),
        Case(2, "orders", "b", ["search_orders"]),
        Case(3, "none", "c", [NONE]),
    ]
    outcomes = [
        score(cases[0], "search_orders", {}),
        score(cases[1], "get_order", {}),
        score(cases[2], NONE, {}),
    ]
    s = summarise(outcomes)
    assert s["tool_correct"] == 2 and s["tool_accuracy"] == 0.667
    assert s["by_category"]["orders"]["tool_accuracy"] == 0.5
    assert s["confusions"] == [{"expected": "search_orders", "chosen": "get_order", "count": 1}]


def test_run_records_errors_and_continues():
    class Flaky:
        name = "fake"

        def __init__(self):
            self.n = 0

        def choose(self, request):
            self.n += 1
            if self.n == 1:
                raise RuntimeError("boom")
            return "search_orders", {}, ""

    cases = [Case(1, "orders", "a", ["search_orders"]), Case(2, "orders", "b", ["search_orders"])]
    outcomes = run(Flaky(), cases)
    assert outcomes[0].error.startswith("RuntimeError") and not outcomes[0].tool_ok
    assert outcomes[1].tool_ok


def test_inline_refs_removes_defs():
    schema = {
        "type": "object",
        "properties": {"items": {"type": "array", "items": {"$ref": "#/$defs/Item"}}},
        "$defs": {"Item": {"type": "object", "properties": {"q": {"type": "integer"}}}},
    }
    out = inline_refs(schema)
    assert "$defs" not in out
    assert out["properties"]["items"]["items"]["properties"]["q"]["type"] == "integer"


async def test_server_tool_schemas_have_no_refs():
    import json

    tools = await server_tools()
    assert len(tools) == 6
    assert "$ref" not in json.dumps([t["parameters"] for t in tools])


def test_run_stops_on_quota_exhausted():
    from evals.run_eval import QuotaExhausted

    class Quota:
        name = "fake"

        def __init__(self):
            self.n = 0

        def choose(self, request):
            self.n += 1
            if self.n == 2:
                raise QuotaExhausted("429 GenerateRequestsPerDayPerProjectPerModel-FreeTier")
            return "search_orders", {}, ""

    cases = [Case(i, "orders", str(i), ["search_orders"]) for i in (1, 2, 3)]
    chooser = Quota()
    outcomes = run(chooser, cases)
    assert [o.id for o in outcomes] == [1]  # stopped; case 2 is not recorded as a miss
    assert chooser.n == 2  # case 3 never attempted


def test_daily_quota_detection():
    from evals.run_eval import _is_daily_quota

    assert _is_daily_quota("quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier")
    assert not _is_daily_quota("quotaId: GenerateRequestsPerMinutePerProjectPerModel-FreeTier")
