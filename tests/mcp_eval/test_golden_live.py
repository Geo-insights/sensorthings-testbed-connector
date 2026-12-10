"""Golden questions, live: the same checks against a real server and its real data.

Skipped unless both MCP_EVAL_URL and MCP_EVAL_PREMIUM_TOKEN are set, e.g.
    MCP_EVAL_URL=https://mcp-staging.geo-insights.nl/mcp MCP_EVAL_PREMIUM_TOKEN=... \\
        python -m pytest tests/mcp_eval/test_golden_live.py -q
MCP_EVAL_PREMIUM_TOKEN must be a premium login (rank_measures, get_policy_requirements and
get_readings_history are premium tools). Calls that change the fake catalogue (mutate)
run offline only.

Every run writes reports/mcp_eval/<UTC date>.json with each check's outcome, known
failures included, so runs can be compared over time.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from eval_checks import CheckResult, Outcome
from eval_harness import check_params, evaluate, load_questions, now_iso, outcome_from, run_question

LIVE_URL = os.environ.get("MCP_EVAL_URL", "").strip()
PREMIUM_TOKEN = os.environ.get("MCP_EVAL_PREMIUM_TOKEN", "").strip()
REPORT_DIR = Path(__file__).resolve().parents[2] / "reports" / "mcp_eval"

# Both are required: without a premium token every premium call answers premium_required,
# and the report would read like a regression of half the checks.
pytestmark = pytest.mark.skipif(not (LIVE_URL and PREMIUM_TOKEN),
                                reason="live eval: set MCP_EVAL_URL and MCP_EVAL_PREMIUM_TOKEN")


@pytest.fixture(scope="module")
def live_results() -> Iterator[dict[str, dict[str, CheckResult]]]:
    import httpx2
    from mcp.client.client import Client
    from mcp.client.streamable_http import streamable_http_client

    async def run_all() -> dict[str, dict[str, list[Outcome]]]:
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {PREMIUM_TOKEN}"}, timeout=httpx2.Timeout(60.0, read=120.0))
        results: dict[str, dict[str, list[Outcome]]] = {}
        async with Client(streamable_http_client(LIVE_URL, http_client=http)) as client:
            async def call(tool: str, args: dict[str, Any], mutate: dict[str, Any] | None) -> Outcome:
                at = now_iso()
                return outcome_from(await client.call_tool(tool, args), at)

            for question in load_questions():
                results[question["id"]] = await run_question(question, call, "live")
        return results

    outcomes = asyncio.run(run_all())
    evaluated: dict[str, dict[str, CheckResult]] = {}
    report: list[dict[str, Any]] = []
    for question in load_questions():
        evaluated[question["id"]] = {}
        for check in question["checks"]:
            if "live" not in check.get("modes", ["offline", "live"]):
                continue
            result = evaluate(check, outcomes[question["id"]])
            evaluated[question["id"]][check["id"]] = result
            report.append({"id": check["id"], "question": question["question"], "severity": check["severity"],
                           "anchor": check.get("anchor"), "passed": result.passed, "detail": result.detail,
                           "known_bad": (check.get("known_bad") or {}).get("live")})
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.UTC)
    sizes = {q: {c: [o.size for o in outs] for c, outs in calls.items()} for q, calls in outcomes.items()}
    (REPORT_DIR / f"{stamp:%Y-%m-%d}.json").write_text(json.dumps({
        "target": LIVE_URL, "run_at": stamp.isoformat(), "checks": report, "response_bytes": sizes,
        "summary": {"passed": sum(r["passed"] for r in report), "failed": sum(not r["passed"] for r in report),
                    "blockers_failed": [r["id"] for r in report if not r["passed"] and r["severity"] == "blocker"]},
    }, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    yield evaluated


@pytest.mark.parametrize(("question_id", "check"), check_params("live"))
def test_golden_question_live(live_results: dict[str, dict[str, CheckResult]], question_id: str,
                              check: dict[str, Any]) -> None:
    result = live_results[question_id][check["id"]]
    assert result.passed, f"{check['id']} [{check['severity']}]: {result.detail}"

