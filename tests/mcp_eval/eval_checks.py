"""Pure checks for the golden-question eval.

Each check reads the structured results of the tool calls of one question and returns a
CheckResult. No check calls anything, so each has its own unit tests
(test_eval_checks.py) and the same check runs offline (fakes) and live (a real server).

The checks test properties a correct answer must have whatever the data: physical
bounds (with their source in questions.yaml), consistency (one value per fact, a unit
with every price), determinism (the same call gives the same answer), and metamorphic
properties (making a measure dearer never raises its rank). None of them asserts an
exact score.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import statistics
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Outcome:
    """One tool call: its structured result (or the error body) and its size."""

    ok: bool
    data: Any
    size: int = 0
    called_at: str | None = None


@dataclass(frozen=True)
class CheckResult:
    passed: bool
    detail: str = ""


Calls = Mapping[str, Sequence[Outcome]]


def _first(calls: Calls, call: str) -> Any:
    outcomes = calls.get(call) or []
    if not outcomes:
        raise KeyError(f"call {call!r} did not run")
    outcome = outcomes[0]
    if not outcome.ok:
        raise ValueError(f"call {call!r} failed: {json.dumps(outcome.data)[:300]}")
    return outcome.data


def _all(calls: Calls, call: str) -> list[Any]:
    out = []
    for outcome in calls.get(call) or []:
        if not outcome.ok:
            raise ValueError(f"call {call!r} failed: {json.dumps(outcome.data)[:300]}")
        out.append(outcome.data)
    return out


def _ok(detail: str = "") -> CheckResult:
    return CheckResult(True, detail)


def _fail(detail: str) -> CheckResult:
    return CheckResult(False, detail)


def _ranked_slugs(data: Mapping[str, Any]) -> list[str]:
    return [str(m.get("slug") or m.get("measure_id")) for m in data.get("measures") or []]


def _flagged(item: Mapping[str, Any]) -> bool:
    """Whether a reading says it is doubtful (any of the shapes a fix might use)."""
    flags = item.get("flags") or item.get("quality_flags")
    if flags:
        return True
    if item.get("plausible") is False or item.get("stale") is True:
        return True
    quality = item.get("quality")
    return isinstance(quality, str) and quality not in ("", "ok", "good")


# -- Context and ranking ---------------------------------------------------------------


def context_resolves(calls: Calls, call: str, gemeente_code: str, buurt_contains: str) -> CheckResult:
    data = _first(calls, call)
    if data.get("gemeente_code") != gemeente_code:
        return _fail(f"gemeente_code {data.get('gemeente_code')!r}, expected {gemeente_code}")
    if buurt_contains.casefold() not in str(data.get("buurt_name") or "").casefold():
        return _fail(f"buurt_name {data.get('buurt_name')!r} does not contain {buurt_contains!r}")
    return _ok()


def _priced(item: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    """(label, mapping that must carry unit_basis and currency) for every price shown."""
    out: list[tuple[str, Mapping[str, Any]]] = []
    cost = item.get("cost") if isinstance(item.get("cost"), Mapping) else item
    if cost.get("capex_typical") is not None or cost.get("opex_typical") is not None:
        out.append(("cost", cost))
    for price in cost.get("prices") or []:
        out.append((f"price {price.get('label')}", price))
    return out


def costs_carry_units(calls: Calls, call: str, list_key: str = "measures") -> CheckResult:
    """Every price shown carries a unit_basis and a currency."""
    data = _first(calls, call)
    bad = []
    for item in data.get(list_key) or []:
        for label, priced in _priced(item):
            if not priced.get("unit_basis") or not priced.get("currency"):
                bad.append(f"{item.get('slug') or item.get('name')}: {label}")
    return _fail("price without unit_basis or currency: " + ", ".join(bad)) if bad else _ok()


def feasibility_not_claimed(calls: Calls, call: str) -> CheckResult:
    """Without a site check, no measure may be called feasible."""
    data = _first(calls, call)
    site = (data.get("context_used") or {}).get("site")
    if site not in (None, "not_evaluated"):
        return _ok(f"site evaluated ({site})")
    claimed = [m.get("slug") for m in data.get("measures") or [] if m.get("feasibility") != "not_evaluated"]
    if claimed:
        return _fail(f"feasibility given without a site check for {claimed}")
    if site is None:
        return _fail("the response does not say whether a site was evaluated (context_used.site)")
    return _ok()


_FEASIBILITY = ("permit_or_assessment_needed", "no_known_constraint", "not_evaluated")
_FITS = ("fits", "unlikely_fit", "unknown")


def site_declared(calls: Calls, call: str) -> CheckResult:
    """A ranking given a site says what the site check found for every measure, or why it could not run."""
    data = _first(calls, call)
    site = (data.get("context_used") or {}).get("site")
    if site == "unavailable":
        caveats = " ".join(data.get("caveats") or []).casefold()
        return _ok("site check unavailable, declared") if "site" in caveats else _fail(
            "site unavailable without a caveat saying so")
    if site not in ("point", "buurt"):
        return _fail(f"a site was given but context_used.site is {site!r}")
    if not (data.get("context_used") or {}).get("site_detail"):
        return _fail("site checked but no site_detail")
    bad = []
    for m in data.get("measures") or []:
        if m.get("feasibility") not in _FEASIBILITY or m.get("urban_form_fit") not in _FITS:
            bad.append(m.get("slug"))
        elif m.get("feasibility") == "permit_or_assessment_needed" and not m.get("constraints"):
            bad.append(f"{m.get('slug')} (no constraint named)")
    return _fail(f"site result incomplete for {bad[:5]}") if bad else _ok(f"site {site}")


def clear_only_with_national_coverage(calls: Calls, call: str) -> CheckResult:
    """'no_known_constraint' is claimed only when every checked layer covers the whole country."""
    data = _first(calls, call)
    layers = ((data.get("context_used") or {}).get("site_detail") or {}).get("layers") or []
    clear = [m.get("slug") for m in data.get("measures") or [] if m.get("feasibility") == "no_known_constraint"]
    if not clear:
        return _ok("no measure claimed clear")
    if not layers:
        return _fail(f"{clear[:3]} claimed clear without any layer listed")
    partial = [layer.get("code") for layer in layers if layer.get("coverage") != "national"]
    return _fail(f"{clear[:3]} claimed clear though {partial} cover only part of the country") if partial else _ok()


def same_order(calls: Calls, call_a: str, call_b: str) -> CheckResult:
    """Owner decision 2026-12-10: a protected area is information only, so it changes no rank and no score."""
    a, b = _first(calls, call_a), _first(calls, call_b)
    key = [(m.get("slug"), m.get("final_score")) for m in a.get("measures") or []]
    other = [(m.get("slug"), m.get("final_score")) for m in b.get("measures") or []]
    return _ok() if key == other else _fail(f"order or scores differ: {key[:3]} vs {other[:3]}")


def constraint_applies(calls: Calls, call: str, code: str) -> CheckResult:
    """The layer applies at the site (so that same_order really compares with and without it)."""
    data = _first(calls, call)
    measures = data.get("measures") or []
    without = [m.get("slug") for m in measures if code not in [c.get("code") for c in m.get("constraints") or []]]
    return _ok() if measures and not without else _fail(f"{code} not named for {without[:3] or 'any measure'}")


def place_explained(calls: Calls, call: str, level: str) -> CheckResult:
    """A ranking shaped by the place names it, gives its facts with their sources, and shows per
    measure what the place did; without place data it says the order is the same everywhere."""
    data = _first(calls, call)
    status, place = (data.get("context_used") or {}).get("place_need"), data.get("place")
    if status == "no_data":
        caveats = " ".join(data.get("caveats") or []).casefold()
        return _ok("no place data, declared") if "same for every municipality" in caveats and not place else _fail(
            "no place data, but the answer does not say the order is the same for every municipality")
    if not place:
        return _fail(f"context_used.place_need is {status!r} but there is no place")
    if place.get("level") != level:
        return _fail(f"place.level is {place.get('level')!r}, expected {level}")
    missing = [k for k in ("area_code", "need", "indicators", "sources", "effect") if not place.get(k)]
    silent = [m.get("slug") for m in data.get("measures") or [] if m.get("rank_without_place") is None]
    if missing or silent:
        return _fail(f"place without {missing}; no rank_without_place for {silent[:3]}")
    return _ok(str(place["effect"]))


def need_raises_weight(calls: Calls, call_low: str, call_high: str, criterion: str) -> CheckResult:
    """With a higher local need the criterion weighs more, every other criterion less, and the
    measure that does best on it never ranks lower. The same measures stay ranked."""
    low, high = _first(calls, call_low), _first(calls, call_high)
    a, b = ({c: float(w["weight"]) for c, w in (d.get("weights") or {}).items()} for d in (low, high))
    if a.keys() != b.keys() or criterion not in a:
        return _fail(f"the weights do not compare: {sorted(a)} and {sorted(b)}")
    wrong = [c for c in a if (b[c] <= a[c] if c == criterion else b[c] >= a[c])]
    if wrong:
        return _fail(f"weights that moved the wrong way: {wrong}")
    ranks = [{str(m["slug"]): int(m["rank"]) for m in d.get("measures") or []} for d in (low, high)]
    if ranks[0].keys() != ranks[1].keys():
        return _fail("the place changed which measures are ranked")
    values = {str(m["slug"]): next(float(c["value"]) for c in m["contributions"] if c["criterion"] == criterion)
              for m in low["measures"]}
    best = max(values, key=lambda s: values[s])
    return _ok(f"{criterion} {a[criterion]:.3f} -> {b[criterion]:.3f}") if ranks[1][best] <= ranks[0][best] else _fail(
        f"{best} fell from {ranks[0][best]} to {ranks[1][best]}")


def goal_keeps_weight(calls: Calls, call: str, criterion: str) -> CheckResult:
    """The place never makes the goal the caller asked for weigh less (to the 4 shown decimals)."""
    w = (_first(calls, call).get("weights") or {}).get(criterion) or {}
    if not w.get("boosted") or w.get("weight_without_place") is None:
        return _fail(f"{criterion} is not the boosted goal, or its weight without the place is not shown")
    return _ok() if w["weight"] >= w["weight_without_place"] - 0.0001 else _fail(
        f"{criterion} weighs {w['weight']}, without the place {w['weight_without_place']}")


def insufficient_compact(calls: Calls, call: str, max_reason_chars: int) -> CheckResult:
    """insufficient_data carries one short reason per measure and its count, not the full notes."""
    data = _first(calls, call)
    items = data.get("insufficient_data") or []
    if data.get("insufficient_count") != len(items):
        return _fail(f"insufficient_count {data.get('insufficient_count')!r} for {len(items)} items")
    bad = [i.get("slug") for i in items
           if not i.get("slug") or not i.get("name") or not isinstance(i.get("reason"), str)
           or len(i["reason"]) > max_reason_chars or "reasons" in i]
    return _fail(f"not compact: {bad[:5]}") if bad else _ok(f"{len(items)} items")


def any_in_top(calls: Calls, call: str, slugs: Sequence[str], top: int) -> CheckResult:
    ranked = _ranked_slugs(_first(calls, call))[:top]
    hits = [s for s in slugs if s in ranked]
    return _ok(f"{hits} in the top {top}") if hits else _fail(f"none of {list(slugs)} in the top {top}: {ranked}")


def ranked_with_cost_not_zeroed(calls: Calls, call: str, slug: str) -> CheckResult:
    """The measure is ranked, and a price it cannot compare does not count as 'most expensive'."""
    data = _first(calls, call)
    measure = next((m for m in data.get("measures") or [] if m.get("slug") == slug), None)
    if measure is None:
        dropped = [i.get("slug") for i in data.get("insufficient_data") or []]
        return _fail(f"{slug} is not ranked (insufficient_data: {slug in dropped})")
    cost = next((c for c in measure.get("contributions") or [] if c.get("criterion") == "cost"), None)
    if cost is None:
        return _ok("no cost criterion in this profile")
    comparable = (measure.get("cost") or {}).get("comparable")
    if not comparable and not cost.get("imputed"):
        return _fail(f"{slug}: cost is not comparable but counted as the measure's own value ({cost.get('value')})")
    if not comparable and cost.get("value", 0) <= 0:
        return _fail(f"{slug}: an incomparable cost scored 0")
    return _ok(f"rank {measure.get('rank')}, cost value {cost.get('value')} (imputed={cost.get('imputed')})")


def differs_or_declares(calls: Calls, call_a: str, call_b: str) -> CheckResult:
    """Two places get different rankings, or the response says plainly that no place input was used
    (two places that look alike may get the same order from their own facts)."""
    a, b = _first(calls, call_a), _first(calls, call_b)
    if _ranked_slugs(a) != _ranked_slugs(b):
        return _ok("the rankings differ")
    if all((d.get("context_used") or {}).get("place_need") in ("used", "partly_used") and d.get("place")
           for d in (a, b)):
        return _ok("identical, each from its own place facts")
    for data in (a, b):
        used = data.get("context_used") or {}
        if used.get("municipality_policy") != "not_used" or used.get("site") != "not_evaluated":
            return _fail(f"identical rankings but context_used claims local input: {used}")
        caveats = " ".join(data.get("caveats") or []).casefold()
        if "same for every municipality" not in caveats:
            return _fail("identical rankings without a caveat that the ranking is the same for every municipality")
    return _ok("identical, and declared as not place-specific")


def local_input_declared(calls: Calls, call_a: str, call_b: str) -> CheckResult:
    """If two places rank differently, the response must say which local input made the difference."""
    a, b = _first(calls, call_a), _first(calls, call_b)
    if _ranked_slugs(a) == _ranked_slugs(b):
        return _ok("identical rankings")
    for data in (a, b):
        used = data.get("context_used") or {}
        # The site check is no reason: protected areas never change the order.
        if used.get("municipality_policy") in (None, "not_used") and used.get("place_need") in (None, "no_data"):
            return _fail(f"the rankings differ but context_used declares no local input: {used}")
    return _ok()


def outputs_differ(calls: Calls, call_a: str, call_b: str) -> CheckResult:
    a, b = _ranked_slugs(_first(calls, call_a)), _ranked_slugs(_first(calls, call_b))
    return _ok() if a != b else _fail(f"identical rankings: {a}")


def deterministic(calls: Calls, call: str) -> CheckResult:
    """Every repeat of the call gave the same answer, byte for byte."""
    results = _all(calls, call)
    if len(results) < 2:
        return _fail("the call needs repeat >= 2")
    first = json.dumps(results[0], sort_keys=True)
    for i, other in enumerate(results[1:], start=2):
        if json.dumps(other, sort_keys=True) != first:
            return _fail(f"call {i} differs from call 1")
    return _ok(f"{len(results)} identical answers")


def rank_not_better(calls: Calls, call_base: str, call_changed: str, slug: str) -> CheckResult:
    """Metamorphic: after the change the measure ranks the same or lower."""
    base, changed = _rank_of(_first(calls, call_base), slug), _rank_of(_first(calls, call_changed), slug)
    if base is None:
        return _fail(f"{slug} not ranked in {call_base}")
    if changed is not None and changed < base:
        return _fail(f"{slug} moved up from {base} to {changed}")
    return _ok(f"{base} -> {changed}")


def rank_not_worse(calls: Calls, call_base: str, call_changed: str, slug: str) -> CheckResult:
    """Metamorphic: after the change the measure ranks the same or higher."""
    base, changed = _rank_of(_first(calls, call_base), slug), _rank_of(_first(calls, call_changed), slug)
    if changed is None:
        return _fail(f"{slug} not ranked in {call_changed}")
    if base is not None and changed > base:
        return _fail(f"{slug} moved down from {base} to {changed}")
    return _ok(f"{base} -> {changed}")


def _rank_of(data: Mapping[str, Any], slug: str) -> int | None:
    return next((int(m["rank"]) for m in data.get("measures") or [] if m.get("slug") == slug), None)


def weights_have_data(calls: Calls, call: str) -> CheckResult:
    """No inert weight: every weighted criterion has a real (not imputed) value for some ranked measure."""
    data = _first(calls, call)
    weights = data.get("weights") or data.get("goal_weights") or {}
    real: set[str] = set()
    for m in data.get("measures") or []:
        for c in m.get("contributions") or []:
            if not c.get("imputed"):
                real.add(str(c.get("criterion")))
    inert = [w for w in weights if w not in real]
    return _fail(f"weights without any real value: {inert}") if inert else _ok()


def criterion_under_review(calls: Calls, call: str, criterion: str) -> CheckResult:
    """Every ranked measure's own value for a criterion under review says so (owner decision
    2026-12-10: scores the server cannot trust are flagged per measure, not only in a caveat)."""
    data = _first(calls, call)
    seen, bad = 0, []
    for m in data.get("measures") or []:
        for c in m.get("contributions") or []:
            if c.get("criterion") == criterion and not c.get("imputed"):
                seen += 1
                if not c.get("under_review") or not c.get("note"):
                    bad.append(m.get("slug"))
    if not seen:
        return _fail(f"no ranked measure has its own {criterion} value")
    if bad:
        return _fail(f"{criterion} not flagged under review for {bad[:5]}")
    if not any(criterion in str(c) for c in data.get("caveats") or []):
        return _fail(f"no caveat mentions {criterion}")
    return _ok(f"{seen} {criterion} values flagged")


def criterion_not_under_review(calls: Calls, call: str, criterion: str) -> CheckResult:
    """A criterion that is no longer under review is not flagged as such, per measure or in a
    caveat (heat after the measure_miner#37 recompute of 2026-12-11): a stale flag would
    tell the client to distrust scores that were fixed."""
    data = _first(calls, call)
    seen, bad = 0, []
    for m in data.get("measures") or []:
        for c in m.get("contributions") or []:
            if c.get("criterion") == criterion and not c.get("imputed"):
                seen += 1
                if c.get("under_review"):
                    bad.append(m.get("slug"))
    if not seen:
        return _fail(f"no ranked measure has its own {criterion} value")
    if bad:
        return _fail(f"{criterion} still flagged under review for {bad[:5]}")
    stale = [c for c in data.get("caveats") or [] if criterion in str(c) and "under review" in str(c)]
    if stale:
        return _fail(f"a caveat still calls {criterion} under review: {stale[0][:80]}")
    return _ok(f"{seen} {criterion} values, none flagged")


def contributions_sum(calls: Calls, call: str, tolerance: float = 0.5) -> CheckResult:
    """Every point of final_score is accounted for: the contributions plus what the place deducts."""
    data = _first(calls, call)
    bad = []
    for m in data.get("measures") or []:
        parts = m.get("contributions")
        if parts is None:
            return _fail(f"{m.get('slug')}: no contributions")
        total = sum(float(c.get("contribution", 0)) for c in parts)
        total += float((m.get("place_adjustment") or {}).get("points", 0))
        if abs(total - float(m.get("final_score", 0))) > tolerance:
            bad.append(f"{m.get('slug')}: {total:.2f} vs {m.get('final_score')}")
    return _fail("; ".join(bad)) if bad else _ok()


def top_differs(calls: Calls, call_a: str, call_b: str, top: int) -> CheckResult:
    a, b = _ranked_slugs(_first(calls, call_a))[:top], _ranked_slugs(_first(calls, call_b))[:top]
    return _ok() if a != b else _fail(f"the top {top} is the same: {a}")


def top_value_at_least(calls: Calls, call: str, criterion: str, minimum: float) -> CheckResult:
    """The best-ranked measure has a real value for the criterion at or above ``minimum``."""
    data = _first(calls, call)
    measures = data.get("measures") or []
    if not measures:
        return _fail("nothing ranked")
    top = measures[0]
    part = next((c for c in top.get("contributions") or [] if c.get("criterion") == criterion), None)
    if part is None:
        return _fail(f"{top.get('slug')} has no {criterion} contribution")
    if part.get("imputed"):
        return _fail(f"{top.get('slug')}: {criterion} is imputed")
    value = float(part.get("value", 0))
    return _ok(f"{top.get('slug')}: {value}") if value >= minimum else _fail(f"{top.get('slug')}: {value} < {minimum}")


def declares_methodology(calls: Calls, call: str) -> CheckResult:
    data = _first(calls, call)
    if not data.get("methodology_version"):
        return _fail("no methodology_version")
    weights = data.get("weights") or {}
    if not weights or any(not (w or {}).get("source") for w in weights.values()):
        return _fail("weights without a source")
    if not data.get("caveats"):
        return _fail("no caveats")
    return _ok()


# -- Policy --------------------------------------------------------------------------


def at_least_one(calls: Calls, call: str, list_key: str, or_reason_key: str = "no_coverage_reason") -> CheckResult:
    data = _first(calls, call)
    items = data.get(list_key) or []
    if items:
        return _ok(f"{len(items)} found")
    if data.get(or_reason_key):
        return _ok(f"none, reason given: {data.get(or_reason_key)}")
    return _fail(f"no {list_key} and no {or_reason_key}")


def requirements_have_issuer_and_validity(calls: Calls, call: str) -> CheckResult:
    data = _first(calls, call)
    bad = [r.get("document_title") for r in data.get("requirements") or []
           if not r.get("issuer_level") or not r.get("validity")]
    return _fail(f"{len(bad)} requirement(s) without issuer_level or validity, e.g. {bad[:3]}") if bad else _ok()


def unit_links_match(calls: Calls, call: str, unit_pattern: str, allowed_measures: Sequence[str]) -> CheckResult:
    """A subsidy whose unit names a thing (EUR per tree) is linked only to measures of that thing."""
    data = _first(calls, call)
    pattern = re.compile(unit_pattern, re.IGNORECASE)
    bad = []
    for r in data.get("requirements") or []:
        if pattern.search(str(r.get("subsidy_unit") or "")):
            wrong = [n for n in r.get("measure_names") or [] if n not in allowed_measures]
            if wrong:
                bad.append(f"{r.get('subsidy_unit')} linked to {wrong}")
    return _fail("; ".join(bad)) if bad else _ok()


def no_unfounded_validity(calls: Calls, call: str) -> CheckResult:
    """'valid' needs an end date; without one the answer must say unknown."""
    data = _first(calls, call)
    bad = [r.get("document_title") for r in data.get("requirements") or []
           if r.get("validity") == "valid" and not r.get("valid_until")]
    return _fail(f"valid without valid_until: {bad}") if bad else _ok()


def empty_sources_explained(calls: Calls, call_sources: str, call_freshness: str, at_least: int = 0) -> CheckResult:
    """A source without stations is marked empty with a note in list_sources, and its no_data in
    get_data_freshness says why; at_least: how many such sources there must be."""
    listed = _first(calls, call_sources).get("sources") or []
    fresh = _first(calls, call_freshness).get("sources") or []
    zero = [s for s in listed if s.get("station_count") == 0]
    bad = [s.get("name") for s in zero if not s.get("empty") or not s.get("note")]
    bad += [f"{s.get('name')} (empty but has stations)" for s in listed
            if s.get("empty") and s.get("station_count") != 0]
    bad += [f"{s.get('source')} (no_data without note)" for s in fresh
            if s.get("status") == "no_data" and not s.get("note")]
    if bad:
        return _fail(f"not explained: {bad}")
    if len(zero) < at_least:
        return _fail(f"{len(zero)} source(s) without stations, expected at least {at_least}")
    return _ok(f"{len(zero)} empty source(s)")


def value_has_unit(calls: Calls, call: str, field: str, unit_field: str, source_field: str) -> CheckResult:
    """A number that is given comes with its unit and source (avg_income 31.4 came without either)."""
    data = _first(calls, call)
    if data.get(field) is None:
        return _ok(f"no {field}")
    missing = [f for f in (unit_field, source_field) if not data.get(f)]
    return _fail(f"{field}={data.get(field)} without {missing}") if missing else _ok(f"{data.get(unit_field)}")


def _document(r: dict[str, Any]) -> tuple[Any, ...]:
    """One document: the publication number in its URL (gmb-2024-170067), else title, date and URL."""
    match = re.search(r"/((?:gmb|prb|wsb|stcrt)-\d{4}-\d+)(?!\d)", str(r.get("source_url") or ""), re.IGNORECASE)
    if match:
        return ("publication", match.group(1).lower())
    return r.get("document_title"), r.get("document_date"), r.get("source_url")


# validity_source of an end that holds for one rule only (a later version dropped its text, the
# regulation went on); mcp_server/catalog_tools.py RULE_ONLY_END. Kept apart: checks call nothing.
_RULE_ONLY_END = "tekst niet meer in "


def _quote_start(text: Any) -> str:
    """The start of a rule's text as a possibly-expired warning quotes it (whitespace folded)."""
    return " ".join(str(text or "").split())[:60]


def _ends_the_document(r: Mapping[str, Any]) -> bool:
    return r.get("validity") == "expired" and not str(r.get("validity_source") or "").startswith(_RULE_ONLY_END)


def expired_documents_warned(calls: Calls, call: str) -> CheckResult:
    """A rule without an end date from a document with an expired rule says it is possibly expired;
    a rule's own end (its text left a later version) is no such rule."""
    data = _first(calls, call)
    requirements = data.get("requirements") or []
    expired = {_document(r) for r in requirements if _ends_the_document(r)}
    bad = [r.get("requirement_text") for r in requirements
           if r.get("validity") == "unknown" and _document(r) in expired and not r.get("validity_warning")]
    if bad:
        return _fail(f"{len(bad)} rule(s) of a document with an expired rule without validity_warning: {bad[:3]}")
    return _ok(f"{len(expired)} document(s) with an expired rule")


def possibly_expired_warned(calls: Calls, call: str, text_pattern: str) -> CheckResult:
    """The rule whose text matches is still validity unknown (never expired) and carries the warning."""
    data = _first(calls, call)
    pattern = re.compile(text_pattern, re.IGNORECASE)
    matching = [r for r in data.get("requirements") or [] if pattern.search(str(r.get("requirement_text") or ""))]
    if not matching:
        return _fail(f"no rule matching {text_pattern!r}")
    bad = [r.get("requirement_text") for r in matching
           if r.get("validity") != "unknown" or "possibly expired" not in str(r.get("validity_warning") or "").lower()]
    return _fail(f"not warned as possibly expired (or not unknown): {bad[:3]}") if bad else _ok()


def probably_expired_warned(calls: Calls, call: str, at_least: int = 0) -> CheckResult:
    """A rule whose probable end (the period in its regulation's title) has passed stays validity
    unknown and says it is probably expired, with the evidence; at_least: how many there must be."""
    # A day of grace: the server's date (UTC) can still be yesterday here.
    yesterday = (dt.date.today() - dt.timedelta(days=1)).isoformat()
    passed = [r for r in _first(calls, call).get("requirements") or []
              if r.get("probably_ended_from") and str(r["probably_ended_from"])[:10] <= yesterday]
    bad = [r.get("requirement_text") for r in passed
           if r.get("validity") != "unknown" or r.get("valid_until")
           or "probably expired" not in str(r.get("validity_warning") or "").lower()
           or not r.get("validity_source")]
    if bad:
        return _fail(f"probable end passed, not warned with evidence (or not unknown): {bad[:3]}")
    if len(passed) < at_least:
        return _fail(f"{len(passed)} rule(s) past a probable end, expected at least {at_least}")
    return _ok(f"{len(passed)} rule(s) probably expired")


def rule_end_stays_with_its_rule(calls: Calls, call: str, at_least: int = 0) -> CheckResult:
    """A rule's own end (its text left a later version) does not make the rest of its document
    possibly expired; at_least: how many such documents there must be."""
    requirements = _first(calls, call).get("requirements") or []
    own_ends: dict[tuple[Any, ...], list[str]] = {}
    for r in requirements:
        if r.get("validity") == "expired" and not _ends_the_document(r):
            own_ends.setdefault(_document(r), []).append(_quote_start(r.get("requirement_text")))
    # The server warns from all expired rules of the municipality, also ones this answer leaves out
    # (row limit), so a warning is wrong only where it quotes a rule's own end.
    bad = [r.get("requirement_text") for r in requirements
           if "possibly expired" in (warning := " ".join(str(r.get("validity_warning") or "").split())).lower()
           and any(q and q in warning for q in own_ends.get(_document(r), []))]
    if bad:
        return _fail(f"possibly expired only because one sentence left a later version: {bad[:3]}")
    if len(own_ends) < at_least:
        return _fail(f"{len(own_ends)} document(s) with only a rule's own end, expected at least {at_least}")
    return _ok(f"{len(own_ends)} document(s) with a rule's own end")


def issuer_labelled(calls: Calls, call: str, url_pattern: str, level: str, at_least: int = 0) -> CheckResult:
    """Every requirement from such a document is labelled level; at_least: how many must be there."""
    data = _first(calls, call)
    pattern = re.compile(url_pattern)
    matching = [r for r in data.get("requirements") or [] if pattern.search(str(r.get("source_url") or ""))]
    if len(matching) < at_least:
        return _fail(f"{len(matching)} requirement(s) from such a document, expected at least {at_least}")
    if not matching:
        return _ok("no requirement from such a document")
    bad = [r.get("document_title") for r in matching if r.get("issuer_level") != level]
    return _fail(f"{len(bad)} requirement(s) not labelled {level}: {bad[:3]}") if bad else _ok()


def own_rules_first(calls: Calls, call: str) -> CheckResult:
    """The municipality's own rules (gemeente) come before those of other authorities, and the split is counted."""
    data = _first(calls, call)
    levels = [r.get("issuer_level") for r in data.get("requirements") or []]
    if not isinstance(data.get("issuer_counts"), Mapping):
        return _fail("no issuer_counts")
    first_other = next((i for i, lvl in enumerate(levels) if lvl != "gemeente"), len(levels))
    late = [i for i, lvl in enumerate(levels) if lvl == "gemeente" and i > first_other]
    return _fail(f"own rules after other authorities' at positions {late[:5]}") if late else _ok(
        f"issuer_counts {dict(data['issuer_counts'])}")


def link_cap(calls: Calls, call: str, max_links: int) -> CheckResult:
    """A rule about specific measures names at most max_links. A condition of a whole scheme or a
    kind of project may name all the scheme covers (owner decision 2026-12-12), but then says what
    it is about; a rule nobody reviewed counts as one about measures."""
    data = _first(calls, call)
    bad, unexplained = [], []
    for r in data.get("requirements") or []:
        if r.get("applies_to") in (None, "measures"):
            if len(r.get("measure_names") or []) > max_links:
                bad.append((r.get("document_title"), len(r.get("measure_names") or [])))
        elif not r.get("activity") or (r["applies_to"] == "other_activity" and r.get("measure_names")):
            unexplained.append((r.get("document_title"), r["applies_to"]))
    if unexplained:
        return _fail(f"a wider label without its activity, or with measures it is not about: {unexplained[:3]}")
    return _fail(f"rules linked to more than {max_links} measures: {bad}") if bad else _ok()


def first_match(calls: Calls, call: str, list_key: str, field: str, value: str) -> CheckResult:
    items = _first(calls, call).get(list_key) or []
    if not items:
        return _fail("no match")
    got = items[0].get(field)
    return _ok() if got == value else _fail(f"first {field} is {got!r}, expected {value!r}")


# -- Measure facts -------------------------------------------------------------------


def single_value_per_fact(calls: Calls, call: str) -> CheckResult:
    """No performance parameter appears twice with different typical values."""
    bad = []
    for detail in _all(calls, call):
        seen: dict[str, set[float]] = {}
        for p in detail.get("performance") or []:
            if p.get("value_typical") is not None:
                seen.setdefault(p["parameter_key"], set()).add(float(p["value_typical"]))
        bad += [f"{detail.get('slug')}.{k}: {sorted(v)}" for k, v in seen.items() if len(v) > 1]
    return _fail("; ".join(bad)) if bad else _ok()


def _param_values(detail: Mapping[str, Any], key: str) -> list[float]:
    return [float(p["value_typical"]) for p in detail.get("performance") or []
            if p.get("parameter_key") == key and p.get("value_typical") is not None]


def not_more_than(calls: Calls, call: str, slug_low: str, slug_high: str, parameter: str) -> CheckResult:
    """slug_low's largest value of the parameter does not exceed slug_high's largest."""
    details = {d.get("slug"): d for d in _all(calls, call)}
    low, high = _param_values(details.get(slug_low) or {}, parameter), _param_values(details.get(slug_high) or {}, parameter)
    if not low or not high:
        return _fail(f"{parameter} missing for {slug_low if not low else slug_high}")
    return _ok() if max(low) <= max(high) else _fail(f"{slug_low} {max(low)} > {slug_high} {max(high)}")


# -- Sensor readings -----------------------------------------------------------------


def readings_within_bounds(calls: Calls, call: str, bounds: Mapping[str, Sequence[float]]) -> CheckResult:
    """No reading outside its physical bounds is returned without a flag."""
    data = _first(calls, call)
    bad = []
    for r in data.get("readings") or []:
        limits = bounds.get(str(r.get("parameter")))
        value = r.get("value")
        if limits is None or not isinstance(value, int | float):
            continue
        if not (limits[0] <= value <= limits[1]) and not _flagged(r):
            bad.append(f"{r.get('station_name')} {r.get('parameter')} = {value}")
    return _fail(f"{len(bad)} impossible value(s) unflagged: {bad}") if bad else _ok()


def outliers_flagged(calls: Calls, call: str, factor: float, min_readings: int) -> CheckResult:
    """A reading more than ``factor`` times the median of its parameter nearby carries a flag."""
    data = _first(calls, call)
    by_param: dict[str, list[dict[str, Any]]] = {}
    for r in data.get("readings") or []:
        if isinstance(r.get("value"), int | float):
            by_param.setdefault(str(r.get("parameter")), []).append(r)
    bad = []
    for param, readings in by_param.items():
        if len(readings) < min_readings:
            continue
        med = statistics.median(abs(float(r["value"])) for r in readings)
        if med <= 0:
            continue
        bad += [f"{r.get('station_name')} {param} = {r['value']} (median {med})" for r in readings
                if abs(float(r["value"])) > factor * med and not _flagged(r)]
    return _fail(f"unflagged outliers: {bad}") if bad else _ok()


def _stale_flagged(item: Mapping[str, Any]) -> bool:
    """Whether a reading carries a stale flag (any of the shapes a fix might use)."""
    if item.get("stale") is True:
        return True
    flags = item.get("flags") or item.get("quality_flags") or []
    return any("stale" in str(f.get("code", "") if isinstance(f, Mapping) else f).lower() for f in flags)


def stale_flagged(calls: Calls, call: str, max_age_hours: float) -> CheckResult:
    """A 'latest' reading older than max_age_hours carries a stale flag.

    An age alone is not enough: every reading carries age_seconds, so a client would have to
    notice an old one by itself, which is what the eval of 2026-12-10 showed it does not.
    A source that publishes late by nature has its own, longer limit (BRO groundwater: a year,
    mcp_server/sources.py); max_age_hours is the limit of all other sources.
    """
    from mcp_server.sources import BY_KEY

    outcome = (calls.get(call) or [None])[0]
    if outcome is None or not outcome.ok:
        raise ValueError(f"call {call!r} failed")
    now = dt.datetime.fromisoformat(outcome.called_at) if outcome.called_at else dt.datetime.now(dt.UTC)
    bad = []
    for r in outcome.data.get("readings") or []:
        ts = r.get("timestamp")
        if not ts:
            continue
        when = dt.datetime.fromisoformat(str(ts).split("/")[0].replace("Z", "+00:00"))
        age_h = (now - when).total_seconds() / 3600
        meta = BY_KEY.get(str(r.get("source")))
        limit_h = max(max_age_hours, meta.offline_after_s / 3600) if meta else max_age_hours
        if age_h > limit_h and not _stale_flagged(r):
            bad.append(f"{r.get('station_name')} {r.get('parameter')} {age_h:.0f} h old")
    return _fail(f"stale readings without a flag: {bad}") if bad else _ok()


def empty_has_reason(calls: Calls, call: str, list_key: str, source: str | None = None) -> CheckResult:
    """An empty result says why; with ``source``, the reason names that source (the one that
    would measure it), so "why" is answerable rather than a generic "nothing found"."""
    data = _first(calls, call)
    if data.get(list_key):
        return _ok("not empty")
    reason = data.get("reason") or data.get("empty_reason") or data.get("no_data_reason")
    if not reason:
        return _fail(f"no {list_key} and no reason given")
    if source is not None:
        named = [s.get("source") for s in (reason.get("sources") or [])] if isinstance(reason, Mapping) else []
        if source not in named:
            return _fail(f"the reason does not name {source}: {reason}")
    return _ok(f"empty: {reason}")


# Samen Meten republishes Sensor.Community sensor N as LTD_N and Ohnics device X as OHN_X.
_SAME_SENSOR = (re.compile(r"(?:SensorCommunity |SamenMeten LTD_)(\d+)$"), re.compile(r"(?:Ohnics |SamenMeten OHN_)(\S+)$"))


def sensor_counted_once(calls: Calls, call: str) -> CheckResult:
    """No physical sensor appears twice for one parameter (once directly, once as a Samen Meten copy)."""
    seen: dict[tuple[int, str, str], str] = {}
    bad = []
    for r in _first(calls, call).get("readings") or []:
        name = str(r.get("station_name") or "")
        for i, pattern in enumerate(_SAME_SENSOR):
            m = pattern.search(name)
            if m:
                key = (i, m.group(1), str(r.get("parameter")))
                if key in seen and seen[key] != r.get("source"):
                    bad.append(f"{name} and {key[1]} ({key[2]})")
                seen.setdefault(key, str(r.get("source")))
    return _fail(f"listed twice: {bad}") if bad else _ok()


def no_name_prefix(calls: Calls, call: str, prefix: str) -> CheckResult:
    """Station names reach the client without an internal prefix."""
    data = _first(calls, call)
    items = list(data.get("readings") or []) + list(data.get("stations") or [])
    bad = sorted({str(i.get("station_name")) for i in items if str(i.get("station_name") or "").startswith(prefix)})
    return _fail(f"internal names: {bad[:5]}") if bad else _ok()


def withheld_reported(calls: Calls, call: str, parameters: Sequence[str]) -> CheckResult:
    """The impossible values of these parameters are counted in withheld, with bounds and a source,
    never dropped without a word."""
    groups = {g.get("parameter"): g for g in _first(calls, call).get("withheld") or []}
    missing = [p for p in parameters if p not in groups or not groups[p].get("count")]
    if missing:
        return _fail(f"not reported as withheld: {missing}")
    unsourced = [p for p in parameters if not groups[p].get("bounds_source") or not groups[p].get("bounds")]
    return _fail(f"withheld without bounds or a source: {unsourced}") if unsourced else _ok()


def history_accounted(calls: Calls, call: str) -> CheckResult:
    """total_readings counts what is returned, and a cut answer says what was cut."""
    data = _first(calls, call)
    returned = sum(len(st.get("readings") or []) for st in data.get("stations") or [])
    if data.get("total_readings") != returned:
        return _fail(f"total_readings {data.get('total_readings')} but {returned} returned")
    if data.get("truncated") and not data.get("truncation_note"):
        return _fail("truncated without a truncation_note")
    return _ok(f"{returned} readings, truncated={data.get('truncated')}")


def history_keeps_newest(calls: Calls, call: str, max_gap_hours: float) -> CheckResult:
    """Every station's newest reading lies within max_gap_hours of the end of the period: a cut
    keeps the newest data, never the oldest."""
    import datetime as dt

    data = _first(calls, call)
    end = dt.datetime.fromisoformat(str(data["period_end"]).replace("Z", "+00:00"))
    bad = []
    for st in data.get("stations") or []:
        times = [dt.datetime.fromisoformat(str(r["timestamp"]).replace("Z", "+00:00")) for r in st.get("readings") or []]
        if times and (end - max(times)).total_seconds() / 3600 > max_gap_hours:
            bad.append(f"{st.get('station_name')}: newest {max(times).isoformat()}")
    if not data.get("stations"):
        return _fail("no stations")
    return _fail(f"newest data not kept: {bad}") if bad else _ok()


def parameter_display(calls: Calls, call: str, name: str, display_name: str) -> CheckResult:
    params = {p.get("name"): p for p in _first(calls, call).get("parameters") or []}
    got = (params.get(name) or {}).get("display_name")
    return _ok() if got == display_name else _fail(f"{name} is shown as {got!r}, expected {display_name!r}")


def max_size(calls: Calls, call: str, max_bytes: int) -> CheckResult:
    sizes = [o.size for o in calls.get(call) or []]
    if not sizes:
        return _fail(f"call {call!r} did not run")
    return _ok(f"{max(sizes)} bytes") if max(sizes) <= max_bytes else _fail(f"{max(sizes)} bytes > {max_bytes}")


def total_size(calls: Calls, calls_ids: Sequence[str], max_bytes: int) -> CheckResult:
    total = sum(o.size for c in calls_ids for o in calls.get(c) or [])
    return _ok(f"{total} bytes") if total <= max_bytes else _fail(f"{total} bytes > {max_bytes}")


CHECKS: dict[str, Callable[..., CheckResult]] = {
    fn.__name__: fn for fn in (
        context_resolves, costs_carry_units, feasibility_not_claimed, site_declared,
        clear_only_with_national_coverage, same_order, constraint_applies, place_explained, need_raises_weight,
        goal_keeps_weight,
        insufficient_compact, own_rules_first,
        any_in_top, ranked_with_cost_not_zeroed,
        differs_or_declares, local_input_declared, outputs_differ, deterministic, rank_not_better,
        rank_not_worse, weights_have_data, criterion_under_review, criterion_not_under_review,
        contributions_sum, top_differs, top_value_at_least,
        declares_methodology, at_least_one, requirements_have_issuer_and_validity, unit_links_match,
        no_unfounded_validity, expired_documents_warned, possibly_expired_warned, probably_expired_warned,
        rule_end_stays_with_its_rule, value_has_unit,
        empty_sources_explained, issuer_labelled, link_cap,
        first_match, single_value_per_fact, not_more_than,
        readings_within_bounds, outliers_flagged, stale_flagged, empty_has_reason, parameter_display,
        max_size, total_size, sensor_counted_once, no_name_prefix, withheld_reported, history_accounted,
        history_keeps_newest,
    )
}
