"""Golden questions, offline: the real server in-process, on fakes seeded with production's shapes.

protects: the ten client questions of 2026-12-10 (questions.yaml) keep getting answers
          with units, declared limits, deterministic order and explainable scores; the
          known failures stay visible as strict xfails linked to their issue; domain
          anchors that hold today fail the run when they stop holding
fails_when: a tool loses a unit, a caveat or its determinism, or a known failure is fixed
            without removing its xfail marker (XPASS)
no_claim: that production's data is right (test_golden_live.py runs the same checks there)

The server's upstream singletons are swapped for the eval fakes for the duration of this
module and restored afterwards, so the contract tests' fakes are untouched.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import eval_fakes
import httpx
import pytest
from eval_checks import CHECKS, Outcome
from eval_harness import check_params, evaluate, load_questions, now_iso, outcome_from, run_question


@pytest.fixture(scope="module")
def offline_results() -> Iterator[dict[str, dict[str, list[Outcome]]]]:
    from mcp.client.client import Client

    from mcp_server import server
    from mcp_server.frost_client import FrostReadClient
    from mcp_server.supabase_client import SupabaseReadClient

    data = eval_fakes.EvalData()
    saved = (server._frost_client, server._supabase_client)
    server._frost_client = FrostReadClient(base_url=eval_fakes.FROST_BASE,
                                           transport=httpx.MockTransport(eval_fakes.frost_handler))
    # No cache: a repeated call must reach the (deliberately unordered) fakes again.
    server._supabase_client = SupabaseReadClient(url=eval_fakes.SUPABASE_URL, anon_key="anon", cache_ttl=0,
                                                 transport=httpx.MockTransport(eval_fakes.supabase_handler(data)))
    server.clear_caches()

    async def run_all() -> dict[str, dict[str, list[Outcome]]]:
        results: dict[str, dict[str, list[Outcome]]] = {}
        async with Client(server.mcp) as client:
            async def call(tool: str, args: dict[str, Any], mutate: dict[str, Any] | None) -> Outcome:
                with data.mutated(mutate):
                    at = now_iso()
                    return outcome_from(await client.call_tool(tool, args), at)

            for question in load_questions():
                results[question["id"]] = await run_question(question, call, "offline", server.clear_caches)
        return results

    try:
        yield asyncio.run(run_all())
    finally:
        server._frost_client, server._supabase_client = saved
        server.clear_caches()


@pytest.mark.parametrize(("question_id", "check"), check_params("offline"))
def test_golden_question(offline_results: dict[str, dict[str, list[Outcome]]], question_id: str,
                         check: dict[str, Any]) -> None:
    result = evaluate(check, offline_results[question_id])
    assert result.passed, f"{check['id']} [{check['severity']}]: {result.detail}"


def test_questions_file_is_well_formed() -> None:
    questions = load_questions()
    assert len(questions) == 10
    ids = [c["id"] for q in questions for c in q["checks"]]
    assert len(ids) == len(set(ids)), "check ids must be unique"
    for q in questions:
        call_ids = {c["id"] for c in q["calls"]}
        for check in q["checks"]:
            assert check["fn"] in CHECKS, check["id"]
            assert check["severity"] in ("blocker", "major", "minor"), check["id"]
            assert check["id"].startswith(q["id"] + "."), check["id"]
            referenced = [v for k, v in (check.get("params") or {}).items() if k.startswith("call")]
            for ref in referenced:
                for name in ref if isinstance(ref, list) else [ref]:
                    assert name in call_ids, f"{check['id']} refers to unknown call {name}"
            for reason in (check.get("known_bad") or {}).values():
                assert reason and ("issues/" in reason or reason.startswith("connector follow-up")), check["id"]
            if check.get("anchor"):
                # An anchor names its pending source; when it fails today, its xfail says the same.
                assert "source to be agreed" in check["anchor"], check["id"]
                for reason in (check.get("known_bad") or {}).values():
                    assert reason == check["anchor"], check["id"]


def test_the_fake_applies_the_issuer_filter_the_server_sends() -> None:
    """The province's rules pass the server's PostgREST filter; the municipality's do not.

    Without this, q4.provincial_filter would pass on the server's own post-filter even if the
    PostgREST filter it sends matched nothing (or everything) on production.
    """
    handle = eval_fakes.supabase_handler(eval_fakes.EvalData())
    tree = "(document_identifier.like.prb-*,source_url.like.*/prb-*)"
    request = httpx.Request("GET", "http://supabase.test/rest/v1/measure_policy_context",
                            params={"gemeente_code": "eq.GM0344", "or": tree})
    docs = {r["document_identifier"] for r in handle(request).json()}
    assert docs == {"prb-2025-19188"}
