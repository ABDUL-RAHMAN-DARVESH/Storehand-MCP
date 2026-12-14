"""Tool-selection eval: does the model pick the right storehand tool (and arguments)?

For each store-owner request in evals/requests.jsonl we send the request, the
server's instructions and the server's REAL tool schemas (read over MCP from
storehand_mcp.server) to an LLM, and record the FIRST tool it calls. Tools are
never executed, so this does not touch the store.

    uv sync --extra eval
    uv run --extra eval python -m evals.run_eval                     # all 50 cases
    uv run --extra eval python -m evals.run_eval --limit 5           # quick smoke run
    uv run --extra eval python -m evals.run_eval --list-models       # models your key can use
    uv run --extra eval python -m evals.run_eval --resume evals/results/<file>.json

If the free daily quota runs out, the run stops, saves what it has, and prints the
--resume command to finish the remaining cases after the quota resets.

Needs GEMINI_API_KEY (free key from Google AI Studio) and GEMINI_MODEL in .env.
Results are saved to evals/results/<timestamp>_<model>.json.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import re
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from mcp import Client

from storehand_mcp.app import INSTRUCTIONS
from storehand_mcp.config import Settings
from storehand_mcp.server import mcp

HERE = Path(__file__).parent
CASES_PATH = HERE / "requests.jsonl"
RESULTS_DIR = HERE / "results"
NONE = "none"
REQUEST_TIMEOUT_MS = 60_000
MAX_ATTEMPTS = 5

SYSTEM_PROMPT = (
    INSTRUCTIONS
    + "\nYou are helping the owner of a Shopify store. Use a tool when one fits the request. "
    "If no tool fits, or the request is too vague to act on, answer in text (or ask a "
    "clarifying question) without calling a tool."
)


# ----------------------------------------------------------------- data model


@dataclass
class Case:
    id: int
    category: str
    request: str
    expected: list[str]
    args: dict[str, Any] = field(default_factory=dict)


@dataclass
class Outcome:
    id: int
    category: str
    request: str
    expected: list[str]
    chosen: str
    chosen_args: dict[str, Any]
    tool_ok: bool
    args_checked: bool
    args_ok: bool | None
    arg_mismatches: list[str]
    text: str = ""
    error: str = ""


def load_cases(path: Path = CASES_PATH) -> list[Case]:
    cases = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            cases.append(Case(**json.loads(line)))
    ids = [c.id for c in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate case ids in requests.jsonl")
    return cases


# -------------------------------------------------------------------- scoring


def _norm(v: Any) -> Any:
    if isinstance(v, str):
        return v.strip().lower()
    if isinstance(v, bool):
        return v
    if isinstance(v, int | float):
        return float(v)
    return v


def arg_matches(expected: Any, actual: Any) -> bool:
    """Expected value rules: "~text" = case-insensitive substring; a list = any of these;
    anything else = equal (numbers compared as numbers, strings case-insensitively)."""
    if isinstance(expected, list):
        return any(arg_matches(e, actual) for e in expected)
    if isinstance(expected, str) and expected.startswith("~"):
        return isinstance(actual, str) and expected[1:].lower() in actual.lower()
    if isinstance(expected, bool) or isinstance(actual, bool):
        return expected is actual
    if isinstance(expected, int | float) and isinstance(actual, str):
        try:
            actual = float(actual)
        except ValueError:
            return False
    return _norm(expected) == _norm(actual)


def score(case: Case, chosen: str, chosen_args: dict[str, Any]) -> Outcome:
    tool_ok = chosen in case.expected
    # Arguments are checked only when the model chose the case's primary tool.
    args_checked = bool(case.args) and chosen == case.expected[0]
    mismatches = []
    if args_checked:
        for key, want in case.args.items():
            got = chosen_args.get(key)
            if not arg_matches(want, got):
                mismatches.append(f"{key}: expected {want!r}, got {got!r}")
    return Outcome(
        id=case.id,
        category=case.category,
        request=case.request,
        expected=case.expected,
        chosen=chosen,
        chosen_args=chosen_args,
        tool_ok=tool_ok,
        args_checked=args_checked,
        args_ok=(not mismatches) if args_checked else None,
        arg_mismatches=mismatches,
    )


def summarise(outcomes: list[Outcome]) -> dict[str, Any]:
    n = len(outcomes)
    tool_ok = sum(o.tool_ok for o in outcomes)
    checked = [o for o in outcomes if o.args_checked]
    args_ok = sum(1 for o in checked if o.args_ok)
    by_cat: dict[str, list[Outcome]] = defaultdict(list)
    for o in outcomes:
        by_cat[o.category].append(o)
    confusion = Counter((o.expected[0], o.chosen) for o in outcomes if not o.tool_ok)
    return {
        "cases": n,
        "tool_accuracy": round(tool_ok / n, 3) if n else 0.0,
        "tool_correct": tool_ok,
        "args_accuracy": round(args_ok / len(checked), 3) if checked else None,
        "args_correct": args_ok,
        "args_checked": len(checked),
        "errors": sum(1 for o in outcomes if o.error),
        "by_category": {
            cat: {
                "cases": len(items),
                "tool_accuracy": round(sum(o.tool_ok for o in items) / len(items), 3),
            }
            for cat, items in sorted(by_cat.items())
        },
        "confusions": [
            {"expected": e, "chosen": c, "count": k} for (e, c), k in confusion.most_common()
        ],
    }


# ---------------------------------------------------------- tool declarations


def inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Replace local $ref with their $defs so every model API can read the schema."""
    schema = copy.deepcopy(schema)
    defs = schema.pop("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                target = copy.deepcopy(defs[ref.split("/")[-1]])
                rest = {k: v for k, v in node.items() if k != "$ref"}
                return walk({**target, **rest})
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(x) for x in node]
        return node

    return walk(schema)


async def server_tools() -> list[dict[str, Any]]:
    """The exact tool list a client like Claude Desktop sees."""
    async with Client(mcp) as client:
        tools = (await client.list_tools()).tools
    return [
        {
            "name": t.name,
            "description": t.description or "",
            "parameters": inline_refs(t.input_schema),
        }
        for t in tools
    ]


# --------------------------------------------------------------------- models


class QuotaExhausted(Exception):
    """The API quota is used up (e.g. the free daily limit): retrying now is pointless."""


class ToolChooser(Protocol):
    name: str

    def choose(self, request: str) -> tuple[str, dict[str, Any], str]:
        """Return (tool name or 'none', arguments, any text the model wrote)."""


class GeminiChooser:
    def __init__(self, api_key: str, model: str, tools: list[dict], rpm: float) -> None:
        from google import genai
        from google.genai import types

        self._types = types
        # Without a timeout a dropped connection (sleep, Wi-Fi blip) hangs forever.
        self._client = genai.Client(
            api_key=api_key, http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS)
        )
        self.name = model
        self._min_interval = 60.0 / rpm if rpm > 0 else 0.0
        self._last = 0.0
        self._config = types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            temperature=0,
            tools=[
                types.Tool(
                    function_declarations=[
                        types.FunctionDeclaration(
                            name=t["name"],
                            description=t["description"],
                            parameters_json_schema=t["parameters"],
                        )
                        for t in tools
                    ]
                )
            ],
            tool_config=types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(mode="AUTO")
            ),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )

    def _pace(self) -> None:
        wait = self._min_interval - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    def choose(self, request: str) -> tuple[str, dict[str, Any], str]:
        import httpx
        from google.genai import errors

        for attempt in range(MAX_ATTEMPTS):
            self._pace()
            try:
                resp = self._client.models.generate_content(
                    model=self.name, contents=request, config=self._config
                )
                break
            except errors.APIError as exc:
                if exc.code == 429 and (_is_daily_quota(str(exc)) or attempt == MAX_ATTEMPTS - 1):
                    raise QuotaExhausted(str(exc)[:300]) from exc
                if exc.code in (429, 500, 503) and attempt < MAX_ATTEMPTS - 1:
                    delay = min(_retry_delay(str(exc)) or 10 * (attempt + 1), 90)
                    print(f"    rate limited / busy ({exc.code}); waiting {delay:.0f}s", flush=True)
                    time.sleep(delay)
                    continue
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt < MAX_ATTEMPTS - 1:
                    print(f"    network problem ({type(exc).__name__}); retrying", flush=True)
                    time.sleep(5 * (attempt + 1))
                    continue
                raise
        calls = resp.function_calls or []
        text = (resp.text or "") if not calls else ""
        if not calls:
            return NONE, {}, text.strip()[:300]
        first = calls[0]
        return first.name, dict(first.args or {}), ""


def _retry_delay(message: str) -> float | None:
    m = re.search(r"retry(?:Delay| in)['\": ]+(\d+(?:\.\d+)?)s", message)
    return float(m.group(1)) + 1 if m else None


def _is_daily_quota(message: str) -> bool:
    return "perday" in message.lower().replace(" ", "")


def list_models(api_key: str) -> None:
    from google import genai

    client = genai.Client(api_key=api_key)
    for m in client.models.list():
        actions = getattr(m, "supported_actions", None) or []
        if "generateContent" in actions:
            print(m.name.removeprefix("models/"))


# ------------------------------------------------------------------------ run


def run(
    chooser: ToolChooser,
    cases: list[Case],
    on_outcome: Callable[[list[Outcome]], None] | None = None,
) -> list[Outcome]:
    """Run the cases in order. Stops early (returning fewer outcomes) on QuotaExhausted."""
    outcomes: list[Outcome] = []
    for i, case in enumerate(cases, 1):
        try:
            chosen, args, text = chooser.choose(case.request)
            outcome = score(case, chosen, args)
            outcome.text = text
        except QuotaExhausted as exc:
            print(
                f"\nAPI quota used up at case #{case.id}; stopping. ({str(exc)[:120]})", flush=True
            )
            break
        except Exception as exc:  # noqa: BLE001 - record and continue
            outcome = score(case, "error", {})
            outcome.error = f"{type(exc).__name__}: {str(exc)[:200]}"
        mark = "ok " if outcome.tool_ok else "MISS"
        extra = "" if outcome.args_ok in (None, True) else f"  args: {outcome.arg_mismatches}"
        print(
            f"[{mark}] {i:>2}/{len(cases)} #{case.id:<3} {case.request[:55]:<55} -> {outcome.chosen}{extra}",
            flush=True,
        )
        outcomes.append(outcome)
        if on_outcome:
            on_outcome(outcomes)  # save progress so an interrupted run is not lost
    return outcomes


def print_summary(summary: dict[str, Any], model: str) -> None:
    print(
        f"\n=== {model}: {summary['tool_correct']}/{summary['cases']} correct tool "
        f"({summary['tool_accuracy']:.0%})"
    )
    if summary["args_checked"]:
        print(
            f"    arguments right: {summary['args_correct']}/{summary['args_checked']} "
            f"({summary['args_accuracy']:.0%}) of cases where the primary tool was chosen"
        )
    if summary["errors"]:
        print(f"    errors: {summary['errors']}")
    print("\n  by category:")
    for cat, s in summary["by_category"].items():
        print(f"    {cat:<13} {s['tool_accuracy']:>5.0%}  ({s['cases']} cases)")
    if summary["confusions"]:
        print("\n  wrong choices (expected -> chosen):")
        for c in summary["confusions"]:
            print(f"    {c['expected']:<22} -> {c['chosen']:<22} x{c['count']}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Tool-selection eval for storehand-mcp")
    parser.add_argument("--limit", type=int, help="only run the first N cases")
    parser.add_argument("--ids", help="comma-separated case ids to run")
    parser.add_argument("--rpm", type=float, default=8, help="max requests per minute")
    parser.add_argument("--model", help="override GEMINI_MODEL")
    parser.add_argument("--list-models", action="store_true")
    parser.add_argument(
        "--resume", type=Path, help="results file to continue (re-runs missing and errored cases)"
    )
    args = parser.parse_args()

    settings = Settings()
    api_key = settings.gemini_api_key.get_secret_value()
    if not api_key:
        print(
            "GEMINI_API_KEY is not set. Get a free key at https://aistudio.google.com/apikey "
            "and put it in .env (see README > Evaluation)."
        )
        return 1
    if args.list_models:
        list_models(api_key)
        return 0
    model = args.model or settings.gemini_model
    if not model:
        print("Set GEMINI_MODEL in .env (run with --list-models to see options).")
        return 1

    cases = load_cases()
    if args.ids:
        wanted = {int(x) for x in args.ids.split(",")}
        cases = [c for c in cases if c.id in wanted]
    if args.limit:
        cases = cases[: args.limit]

    kept: list[Outcome] = []
    if args.resume:
        previous = json.loads(args.resume.read_text(encoding="utf-8"))
        if not args.model:
            model = previous["model"]
        kept = [Outcome(**o) for o in previous["outcomes"] if not o.get("error")]
        done = {o.id for o in kept}
        cases = [c for c in cases if c.id not in done]
        out, stamp = args.resume, previous["run_at"]
    else:
        RESULTS_DIR.mkdir(exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        out = RESULTS_DIR / f"{stamp}_{re.sub(r'[^A-Za-z0-9.-]', '_', model)}.json"

    tools = asyncio.run(server_tools())
    chooser = GeminiChooser(api_key, model, tools, rpm=args.rpm)
    print(
        f"model: {model} | tools: {len(tools)} | cases to run: {len(cases)}"
        + (f" (resuming, {len(kept)} already done)" if kept else "")
        + "\n",
        flush=True,
    )

    def save(outcomes: list[Outcome], complete: bool) -> None:
        payload = {
            "model": model,
            "run_at": stamp,
            "complete": complete,
            "summary": summarise(outcomes) if outcomes else None,
            "tools": [t["name"] for t in tools],
            "outcomes": [asdict(o) for o in outcomes],
        }
        out.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def merged(new: list[Outcome]) -> list[Outcome]:
        return sorted(kept + new, key=lambda o: o.id)

    new = run(chooser, cases, on_outcome=lambda o: save(merged(o), complete=False))
    outcomes = merged(new)
    complete = len(new) == len(cases)
    save(outcomes, complete=complete)
    if outcomes:
        print_summary(summarise(outcomes), model)
    print(f"\nsaved {out}")
    if not complete:
        print(
            f"\nINCOMPLETE: {len(cases) - len(new)} case(s) not run. After the quota resets, run:\n"
            f"  uv run --extra eval python -m evals.run_eval --resume {out.as_posix()}"
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
