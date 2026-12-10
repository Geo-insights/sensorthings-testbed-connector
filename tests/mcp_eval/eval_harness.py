"""Runs the golden questions (questions.yaml) against a caller and evaluates their checks.

A caller is ``async (tool, args, mutate) -> Outcome``: offline it is an in-process MCP
client on the eval fakes (test_golden_offline.py), live a client of a real server
(test_golden_live.py). This module does the rest the same way for both.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml
from eval_checks import CHECKS, CheckResult, Outcome

QUESTIONS_PATH = Path(__file__).with_name("questions.yaml")

Caller = Callable[[str, dict[str, Any], dict[str, Any] | None], Awaitable[Outcome]]


def load_questions() -> list[dict[str, Any]]:
    return list(yaml.safe_load(QUESTIONS_PATH.read_text(encoding="utf-8"))["questions"])


def _args(raw: Mapping[str, Any]) -> dict[str, Any]:
    args = dict(raw)
    hours = args.pop("start_hours_ago", None)
    if hours is not None:
        start = dt.datetime.now(dt.UTC) - dt.timedelta(hours=float(hours))
        args["start"] = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    return args


def _each_values(spec: Mapping[str, Any], done: Mapping[str, list[Outcome]]) -> list[Any]:
    if "call" not in spec:
        return list(spec["list"])
    outcome = (done.get(spec["call"]) or [None])[0]
    if outcome is None or not outcome.ok:
        return []
    items = outcome.data.get(spec["list"]) or []
    values = [item.get(spec["field"]) for item in items if item.get(spec["field"])]
    return values[: spec["take"]] if "take" in spec else values


async def run_question(question: Mapping[str, Any], call: Caller, mode: str,
                       between_repeats: Callable[[], None] | None = None) -> dict[str, list[Outcome]]:
    """Every call of one question, in order; a call with ``mutate`` runs offline only."""
    done: dict[str, list[Outcome]] = {}
    for spec in question["calls"]:
        if spec.get("mutate") and mode != "offline":
            continue
        outcomes: list[Outcome] = []
        if "each" in spec:
            for value in _each_values(spec["each"], done):
                outcomes.append(await call(spec["tool"], {**_args(spec.get("args") or {}), spec["each"]["arg"]: value},
                                           None))
        else:
            for i in range(int(spec.get("repeat", 1))):
                if i and between_repeats is not None:
                    between_repeats()
                outcomes.append(await call(spec["tool"], _args(spec.get("args") or {}), spec.get("mutate")))
        done[spec["id"]] = outcomes
    return done


def evaluate(check: Mapping[str, Any], calls: Mapping[str, list[Outcome]]) -> CheckResult:
    fn = CHECKS[check["fn"]]
    try:
        return fn(calls, **(check.get("params") or {}))
    except (KeyError, ValueError) as exc:  # a call that failed or did not run fails the check
        return CheckResult(False, f"{type(exc).__name__}: {exc}")


def check_params(mode: str) -> list[Any]:
    """One pytest.param per (question, check) that runs in ``mode``, with its xfail marker."""
    out = []
    for question in load_questions():
        for check in question["checks"]:
            if mode not in check.get("modes", ["offline", "live"]):
                continue
            marks = []
            reason = (check.get("known_bad") or {}).get(mode)
            if reason:
                # Domain anchors have no agreed source yet and live data drifts: neither
                # may fail the run on an unexpected pass (see questions.yaml).
                strict = mode == "offline" and not check.get("anchor")
                marks.append(pytest.mark.xfail(strict=strict, reason=reason))
            out.append(pytest.param(question["id"], check, id=check["id"], marks=marks))
    return out


def outcome_from(result: Any, called_at: str) -> Outcome:
    """An Outcome from an MCP CallToolResult."""
    if result.is_error:
        text = result.content[0].text if result.content else ""
        try:
            body: Any = json.loads(text[text.index("{"):])
        except ValueError:
            body = {"error": "unparsed", "message": text[:500]}
        return Outcome(False, body, len(text.encode()), called_at)
    data = result.structured_content
    return Outcome(True, data, len(json.dumps(data, ensure_ascii=False).encode()), called_at)


def now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat()
