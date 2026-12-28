"""The eval's check functions, on hand-made results: each passes the right shape and fails the wrong one.

protects: the golden-question checks themselves, so a check that cannot fail (or cannot
          pass) is caught here rather than trusted in the eval
fails_when: a check is loosened or its logic drifts from its docstring
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import eval_checks as C
import pytest
from eval_checks import Outcome


def _calls(**results: Any) -> dict[str, list[Outcome]]:
    out: dict[str, list[Outcome]] = {}
    for name, value in results.items():
        values = value if isinstance(value, list) else [value]
        out[name] = [Outcome(True, v, len(str(v))) for v in values]
    return out


def _rank(slugs: list[str], **extra: Any) -> dict[str, Any]:
    return {"measures": [{"slug": s, "rank": i + 1, "feasibility": "not_evaluated", "final_score": 10.0,
                          "contributions": [{"criterion": "heat", "weight": 1.0, "value": 10.0, "imputed": False,
                                             "contribution": 10.0}]}
                         for i, s in enumerate(slugs)],
            "context_used": {"municipality_policy": "not_used", "site": "not_evaluated"},
            "caveats": ["It is the same for every municipality."], **extra}


def test_a_failed_call_fails_the_check_not_the_harness():
    calls = {"x": [Outcome(False, {"error": "boom"})]}
    with pytest.raises(ValueError):
        C.context_resolves(calls, "x", "GM0344", "Lombok")


def test_context_resolves():
    good = {"gemeente_code": "GM0344", "buurt_name": "Lombok-West"}
    assert C.context_resolves(_calls(c=good), "c", "GM0344", "lombok").passed
    assert not C.context_resolves(_calls(c={**good, "gemeente_code": "GM0599"}), "c", "GM0344", "Lombok").passed
    assert not C.context_resolves(_calls(c={**good, "buurt_name": "Oog in Al"}), "c", "GM0344", "Lombok").passed


def test_costs_carry_units():
    ok = {"measures": [{"slug": "a", "cost": {"capex_typical": 10, "unit_basis": "per_m2", "currency": "EUR"}},
                       {"slug": "t", "cost": {"capex_typical": None, "prices": [
                           {"label": "paved", "capex": 5655, "unit_basis": "per_unit", "currency": "EUR"}]}},
                       {"slug": "none", "cost": {"capex_typical": None}}]}
    assert C.costs_carry_units(_calls(r=ok), "r").passed
    flat = {"measures": [{"slug": "w", "capex_typical": 120, "unit_basis": None, "currency": "EUR"}]}
    assert not C.costs_carry_units(_calls(r=flat), "r").passed
    price = {"measures": [{"slug": "t", "cost": {"prices": [{"label": "paved", "capex": 1}]}}]}
    assert not C.costs_carry_units(_calls(r=price), "r").passed


def test_feasibility_not_claimed():
    assert C.feasibility_not_claimed(_calls(r=_rank(["a"])), "r").passed
    claimed = _rank(["a"])
    claimed["measures"][0]["feasibility"] = "feasible"
    assert not C.feasibility_not_claimed(_calls(r=claimed), "r").passed
    silent = {"measures": [{"slug": "a", "feasibility": "not_evaluated"}]}
    assert not C.feasibility_not_claimed(_calls(r=silent), "r").passed  # must say whether a site was checked
    site = {**_rank(["a"]), "context_used": {"site": "point"}}
    site["measures"][0]["feasibility"] = "clear"
    assert C.feasibility_not_claimed(_calls(r=site), "r").passed


def test_any_in_top():
    calls = _calls(r=_rank(["x", "y", "tree"]))
    assert C.any_in_top(calls, "r", ["tree", "trench"], 3).passed
    assert not C.any_in_top(calls, "r", ["tree"], 2).passed


def test_ranked_with_cost_not_zeroed():
    def rank(cost: dict[str, Any], comparable: bool) -> dict[str, Any]:
        return {"measures": [{"slug": "t", "rank": 3, "cost": {"comparable": comparable},
                              "contributions": [{"criterion": "cost", **cost}]}]}
    assert C.ranked_with_cost_not_zeroed(_calls(r=rank({"value": 53.3, "imputed": True}, False)), "r", "t").passed
    assert not C.ranked_with_cost_not_zeroed(_calls(r=rank({"value": 0, "imputed": False}, False)), "r", "t").passed
    assert not C.ranked_with_cost_not_zeroed(_calls(r=rank({"value": 0, "imputed": True}, False)), "r", "t").passed
    gone = {"measures": [], "insufficient_data": [{"slug": "t"}]}
    assert not C.ranked_with_cost_not_zeroed(_calls(r=gone), "r", "t").passed


def test_differs_or_declares_and_local_input_declared():
    same = _calls(a=_rank(["x", "y"]), b=_rank(["x", "y"]))
    assert C.differs_or_declares(same, "a", "b").passed
    assert C.local_input_declared(same, "a", "b").passed
    assert not C.outputs_differ(same, "a", "b").passed
    undeclared = _calls(a=_rank(["x"], caveats=[]), b=_rank(["x"], caveats=[]))
    assert not C.differs_or_declares(undeclared, "a", "b").passed
    claims = _calls(a=_rank(["x"], context_used={"municipality_policy": "used", "site": "not_evaluated"}),
                    b=_rank(["x"]))
    assert not C.differs_or_declares(claims, "a", "b").passed
    differ = _calls(a=_rank(["x", "y"]), b=_rank(["y", "x"]))
    assert C.differs_or_declares(differ, "a", "b").passed
    assert C.outputs_differ(differ, "a", "b").passed
    assert not C.local_input_declared(differ, "a", "b").passed  # differs without saying why
    used = _calls(a=_rank(["x", "y"], context_used={"municipality_policy": "used"}),
                  b=_rank(["y", "x"], context_used={"municipality_policy": "used"}))
    assert C.local_input_declared(used, "a", "b").passed


def test_deterministic():
    assert C.deterministic(_calls(r=[{"a": 1, "b": [1, 2]}, {"b": [1, 2], "a": 1}]), "r").passed
    assert not C.deterministic(_calls(r=[{"b": [1, 2]}, {"b": [2, 1]}]), "r").passed
    assert not C.deterministic(_calls(r=[{"a": 1}]), "r").passed


def test_rank_not_better_and_not_worse():
    base, lower, higher = _rank(["a", "p", "b"]), _rank(["a", "b", "p"]), _rank(["p", "a", "b"])
    assert C.rank_not_better(_calls(x=base, y=lower), "x", "y", "p").passed
    assert C.rank_not_better(_calls(x=base, y=_rank(["a", "b"])), "x", "y", "p").passed  # dropped out
    assert not C.rank_not_better(_calls(x=base, y=higher), "x", "y", "p").passed
    assert C.rank_not_worse(_calls(x=base, y=higher), "x", "y", "p").passed
    assert not C.rank_not_worse(_calls(x=base, y=lower), "x", "y", "p").passed


def test_weights_have_data():
    data = _rank(["a"], weights={"heat": {"source": "x"}})
    assert C.weights_have_data(_calls(r=data), "r").passed
    inert = _rank(["a"], weights={"heat": {"source": "x"}, "cost": {"source": "x"}})
    assert not C.weights_have_data(_calls(r=inert), "r").passed


def test_contributions_sum():
    assert C.contributions_sum(_calls(r=_rank(["a"])), "r").passed
    off = _rank(["a"])
    off["measures"][0]["final_score"] = 11.0
    assert not C.contributions_sum(_calls(r=off), "r").passed
    assert not C.contributions_sum(_calls(r={"measures": [{"slug": "a", "final_score": 3}]}), "r").passed
    deducted = _rank(["a"])
    deducted["measures"][0].update(final_score=7.0, place_adjustment={"points": -3.0})
    assert C.contributions_sum(_calls(r=deducted), "r").passed
    deducted["measures"][0]["place_adjustment"] = None
    assert not C.contributions_sum(_calls(r=deducted), "r").passed


def test_criterion_under_review():
    unflagged = _rank(["a"], caveats=["heat scores are under review"])
    assert not C.criterion_under_review(_calls(r=unflagged), "r", "heat").passed
    flagged = _rank(["a"], caveats=["heat scores are under review"])
    flagged["measures"][0]["contributions"][0].update(under_review=True, note="under review")
    assert C.criterion_under_review(_calls(r=flagged), "r", "heat").passed
    no_caveat = _rank(["a"])
    no_caveat["measures"][0]["contributions"][0].update(under_review=True, note="under review")
    assert not C.criterion_under_review(_calls(r=no_caveat), "r", "heat").passed
    assert not C.criterion_under_review(_calls(r=_rank([])), "r", "heat").passed


def test_criterion_not_under_review():
    assert C.criterion_not_under_review(_calls(r=_rank(["a"])), "r", "heat").passed
    flagged = _rank(["a"])
    flagged["measures"][0]["contributions"][0].update(under_review=True, note="under review")
    assert not C.criterion_not_under_review(_calls(r=flagged), "r", "heat").passed
    stale_caveat = _rank(["a"], caveats=["The heat scores are under review."])
    assert not C.criterion_not_under_review(_calls(r=stale_caveat), "r", "heat").passed
    assert not C.criterion_not_under_review(_calls(r=_rank([])), "r", "heat").passed


def test_top_differs_and_top_value():
    assert C.top_differs(_calls(a=_rank(["x", "y"]), b=_rank(["y", "x"])), "a", "b", 2).passed
    assert not C.top_differs(_calls(a=_rank(["x", "y", "z"]), b=_rank(["x", "y", "q"])), "a", "b", 2).passed
    assert C.top_value_at_least(_calls(r=_rank(["a"])), "r", "heat", 10).passed
    assert not C.top_value_at_least(_calls(r=_rank(["a"])), "r", "heat", 11).passed
    imputed = _rank(["a"])
    imputed["measures"][0]["contributions"][0]["imputed"] = True
    assert not C.top_value_at_least(_calls(r=imputed), "r", "heat", 1).passed


def test_declares_methodology():
    good = _rank(["a"], methodology_version="rank-v2", weights={"heat": {"source": "policy_weights"}})
    assert C.declares_methodology(_calls(r=good), "r").passed
    assert not C.declares_methodology(_calls(r={**good, "methodology_version": ""}), "r").passed
    assert not C.declares_methodology(_calls(r={**good, "weights": {"heat": {}}}), "r").passed


def _req(**kw: Any) -> dict[str, Any]:
    return {"document_title": "gmb-1", "requirement_type": "incentive", "measure_names": ["Rain Garden"],
            "validity": "unknown", "issuer_level": "gemeente", "source_url": "https://x/gmb-2024-1.html", **kw}


def test_value_has_unit():
    args = ("c", "avg_income", "avg_income_unit", "avg_income_source")
    full = {"avg_income": 31.4, "avg_income_unit": "x 1 000 EUR per inhabitant", "avg_income_source": "CBS"}
    assert C.value_has_unit(_calls(c=full), *args).passed
    assert not C.value_has_unit(_calls(c={"avg_income": 31.4}), *args).passed
    assert not C.value_has_unit(_calls(c={**full, "avg_income_source": None}), *args).passed
    assert C.value_has_unit(_calls(c={"avg_income": None}), *args).passed  # nothing given, nothing to label


def test_empty_sources_explained():
    def run(listed: list[dict[str, Any]], fresh: list[dict[str, Any]], at_least: int = 0) -> bool:
        return C.empty_sources_explained(_calls(s={"sources": listed}, f={"sources": fresh}), "s", "f",
                                         at_least).passed

    note = "No stations: ..."
    empty = {"name": "levellog", "station_count": 0, "empty": True, "note": note}
    full = {"name": "knmi_weather", "station_count": 3, "empty": False}
    no_data = {"source": "levellog", "status": "no_data", "note": note}
    assert run([empty, full], [no_data], at_least=1)
    assert not run([{**empty, "empty": False}], [no_data])  # station_count 0 shown as a working source
    assert not run([{**empty, "note": None}], [no_data])
    assert not run([{**full, "empty": True}], [])
    assert not run([empty], [{**no_data, "note": None}])
    assert not run([full], [], at_least=1)


def test_policy_checks():
    calls = _calls(p={"requirements": [_req()]})
    assert C.at_least_one(calls, "p", "requirements").passed
    assert not C.at_least_one(_calls(p={"requirements": []}), "p", "requirements").passed
    assert C.at_least_one(_calls(p={"requirements": [], "no_coverage_reason": "none"}), "p", "requirements").passed
    assert C.requirements_have_issuer_and_validity(calls, "p").passed
    assert not C.requirements_have_issuer_and_validity(_calls(p={"requirements": [_req(issuer_level=None)]}),
                                                       "p").passed
    tree = _req(subsidy_unit="EUR/boom", measure_names=["Blue Roof"])
    assert not C.unit_links_match(_calls(p={"requirements": [tree]}), "p", "boom", ["Tree Trench"]).passed
    assert C.unit_links_match(_calls(p={"requirements": [{**tree, "measure_names": ["Tree Trench"]}]}), "p", "boom",
                              ["Tree Trench"]).passed
    assert not C.no_unfounded_validity(_calls(p={"requirements": [_req(validity="valid")]}), "p").passed
    assert C.no_unfounded_validity(_calls(p={"requirements": [_req(validity="valid", valid_until="2030-01-01")]}),
                                   "p").passed
    ceiling = _req(requirement_text="Plafond 2021/2022", validity="expired", valid_until="2022-12-31")
    roof = _req(requirement_text="Groen dak EUR 10/m2")
    warned = {**roof, "validity_warning": "Possibly expired: another rule of the same document expired"}
    assert not C.expired_documents_warned(_calls(p={"requirements": [ceiling, roof]}), "p").passed
    assert C.expired_documents_warned(_calls(p={"requirements": [ceiling, warned]}), "p").passed
    # Another publication number is another document; the same one with another title is not.
    other_doc = {**ceiling, "source_url": "https://x/gmb-2024-2.html"}
    assert C.expired_documents_warned(_calls(p={"requirements": [other_doc, roof]}), "p").passed
    retitled = {**ceiling, "document_title": "other", "source_url": "https://x/gmb-2024-1.pdf"}
    assert not C.expired_documents_warned(_calls(p={"requirements": [retitled, roof]}), "p").passed
    assert C.possibly_expired_warned(_calls(p={"requirements": [warned]}), "p", "groen dak").passed
    assert not C.possibly_expired_warned(_calls(p={"requirements": [roof]}), "p", "groen dak").passed
    assert not C.possibly_expired_warned(_calls(p={"requirements": [{**warned, "validity": "expired"}]}), "p",
                                         "groen dak").passed
    assert not C.possibly_expired_warned(_calls(p={"requirements": []}), "p", "groen dak").passed
    prb = _req(source_url="https://x/prb-2025-19188.html", issuer_level="gemeente")
    assert not C.issuer_labelled(_calls(p={"requirements": [prb]}), "p", r"/prb-\d{4}-", "provincie").passed
    assert C.issuer_labelled(_calls(p={"requirements": [{**prb, "issuer_level": "provincie"}]}), "p",
                             r"/prb-\d{4}-", "provincie").passed
    assert not C.issuer_labelled(_calls(p={"requirements": []}), "p", ".", "provincie", at_least=1).passed
    wide = _req(measure_names=[str(i) for i in range(6)])
    assert not C.link_cap(_calls(p={"requirements": [wide]}), "p", 5).passed
    assert C.link_cap(calls, "p", 5).passed
    # A wider label lifts the cap only when it says what the rule is about.
    assert not C.link_cap(_calls(p={"requirements": [{**wide, "applies_to": "measures"}]}), "p", 5).passed
    scheme = {**wide, "applies_to": "whole_scheme", "activity": "Verplichtingen"}
    assert C.link_cap(_calls(p={"requirements": [scheme]}), "p", 5).passed
    assert not C.link_cap(_calls(p={"requirements": [{**scheme, "activity": None}]}), "p", 5).passed
    other = _req(applies_to="other_activity", activity="Een groene erfafscheiding")
    assert not C.link_cap(_calls(p={"requirements": [other]}), "p", 5).passed  # still names a measure
    assert C.link_cap(_calls(p={"requirements": [{**other, "measure_names": []}]}), "p", 5).passed


def test_probably_expired_warned():
    def run(*reqs: dict[str, Any], at_least: int = 0) -> bool:
        return C.probably_expired_warned(_calls(p={"requirements": list(reqs)}), "p", at_least).passed

    source = "periode in de titel: Rioleringsplan 2019-2023"
    warned = _req(probably_ended_from="2024-01-01", validity_source=source,
                  validity_warning="Probably expired since 2024-01-01 (periode in de titel: ...)")
    assert run(warned, at_least=1)
    assert not run({**warned, "validity_warning": None})
    assert not run({**warned, "validity_source": None})  # a warning without its evidence
    assert not run({**warned, "validity": "valid", "valid_until": "2999-01-01"})  # a guess is no end date
    future = _req(probably_ended_from="2999-01-01", validity_source=source)
    assert run(future)  # not passed yet: nothing to warn
    assert not run(future, at_least=1)
    # A day of grace: the server's (UTC) date may still be yesterday.
    today = _req(probably_ended_from=dt.date.today().isoformat(), validity_source=source)
    assert run(today) and not run(today, at_least=1)


def test_rule_end_stays_with_its_rule():
    def run(*reqs: dict[str, Any], at_least: int = 0) -> bool:
        return C.rule_end_stays_with_its_rule(_calls(p={"requirements": list(reqs)}), "p", at_least).passed

    own_end = _req(requirement_text="Oude zin", validity="expired", valid_until="2023-06-30",
                   validity_source="tekst niet meer in CVDR1_2, in werking 2023-07-01 (CVDR)")
    sibling = _req(requirement_text="Wadi")

    def warned(quoted: str) -> dict[str, Any]:
        return {**sibling, "validity_warning": f'Possibly expired: another rule of the same document expired on '
                                              f'2023-06-30: "{quoted}". This rule has no end date of its own'}

    assert run(own_end, sibling, at_least=1)
    assert not run(own_end, warned("Oude zin"))
    # The warning quotes an end of the whole regulation: right, also when that rule is not in the
    # answer (the server reads every expired rule of the municipality, past the row limit).
    regulation_end = _req(requirement_text="Plafond", validity="expired", valid_until="2022-12-31",
                          validity_source="CVDR1_2: vervalt per 2023-01-01 (CVDR)")
    assert run(own_end, regulation_end, warned("Plafond"))
    assert run(own_end, warned("Plafond"))
    assert not run(sibling, at_least=1)
    # And expired_documents_warned does not ask for a warning a rule's own end does not give.
    assert C.expired_documents_warned(_calls(p={"requirements": [own_end, sibling]}), "p").passed
    assert not C.expired_documents_warned(_calls(p={"requirements": [regulation_end, sibling]}), "p").passed


def test_first_match():
    calls = _calls(l={"municipalities": [{"cbs_code": "GM0344"}, {"cbs_code": "GM0353"}]})
    assert C.first_match(calls, "l", "municipalities", "cbs_code", "GM0344").passed
    assert not C.first_match(calls, "l", "municipalities", "cbs_code", "GM0353").passed


def _detail(slug: str, *values: float, key: str = "cooling_effect_deg_c") -> dict[str, Any]:
    return {"slug": slug, "performance": [{"parameter_key": key, "value_typical": v} for v in values]}


def test_measure_fact_checks():
    assert C.single_value_per_fact(_calls(d=[_detail("a", 1.7, 1.7), _detail("b", 2.0)]), "d").passed
    assert not C.single_value_per_fact(_calls(d=[_detail("a", 1.7, 2.0)]), "d").passed
    calls = _calls(d=[_detail("tree", 1.7, 2.0), _detail("paver", 3.9)])
    assert not C.not_more_than(calls, "d", "paver", "tree", "cooling_effect_deg_c").passed
    assert C.not_more_than(calls, "d", "tree", "paver", "cooling_effect_deg_c").passed
    assert not C.not_more_than(calls, "d", "missing", "tree", "cooling_effect_deg_c").passed


def _reading(param: str, value: float, **kw: Any) -> dict[str, Any]:
    return {"parameter": param, "value": value, "station_name": "s", "timestamp": "2026-12-10T12:00:00Z", **kw}


def test_readings_within_bounds():
    bounds = {"Air temperature": [-35, 45]}
    assert C.readings_within_bounds(_calls(r={"readings": [_reading("Air temperature", 6.0)]}), "r", bounds).passed
    bad = {"readings": [_reading("Air temperature", -142.51)]}
    assert not C.readings_within_bounds(_calls(r=bad), "r", bounds).passed
    flagged = {"readings": [_reading("Air temperature", -142.51, flags=["implausible"])]}
    assert C.readings_within_bounds(_calls(r=flagged), "r", bounds).passed


def test_outliers_flagged():
    values = [4.1, 8.5, 12.0, 27.9, 226.7]
    data = {"readings": [_reading("PM2.5 concentration", v) for v in values]}
    assert not C.outliers_flagged(_calls(r=data), "r", 10, 3).passed
    data["readings"][-1]["quality"] = "suspect"
    assert C.outliers_flagged(_calls(r=data), "r", 10, 3).passed
    few = {"readings": [_reading("PM10 concentration", v) for v in (5, 500)]}
    assert C.outliers_flagged(_calls(r=few), "r", 10, 3).passed  # too few to judge


def test_stale_flagged():
    def calls(**kw: Any) -> dict[str, list[Outcome]]:
        data = {"readings": [_reading("PM2.5 concentration", 15, timestamp="2026-12-02T16:00:00Z", **kw)]}
        return {"r": [Outcome(True, data, 0, "2026-12-10T12:00:00+00:00")]}
    assert not C.stale_flagged(calls(), "r", 24).passed
    assert C.stale_flagged(calls(stale=True), "r", 24).passed
    assert C.stale_flagged(calls(flags=[{"code": "stale", "detail": "190 hours old"}]), "r", 24).passed
    # An age alone, or another flag, does not say "stale".
    assert not C.stale_flagged(calls(age_seconds=700000), "r", 24).passed
    assert not C.stale_flagged(calls(flags=[{"code": "outlier", "detail": "far"}]), "r", 24).passed


def test_empty_and_parameter_checks():
    assert not C.empty_has_reason(_calls(r={"readings": []}), "r", "readings").passed
    assert C.empty_has_reason(_calls(r={"readings": [], "reason": "no source"}), "r", "readings").passed
    assert C.empty_has_reason(_calls(r={"readings": [1]}), "r", "readings").passed
    params = _calls(p={"parameters": [{"name": "water_level", "display_name": "Groundwater level"}]})
    assert C.parameter_display(params, "p", "water_level", "Groundwater level").passed
    assert not C.parameter_display(params, "p", "water_level", "Water level").passed


def _sited(feasibility: str = "not_evaluated", coverage: str = "partial", **measure: Any) -> dict[str, Any]:
    data = _rank(["a"])
    data["measures"][0].update({"feasibility": feasibility, "urban_form_fit": "fits", **measure})
    data["context_used"] = {"municipality_policy": "not_used", "site": "point", "site_detail": {"layers": [
        {"code": "natura2000", "coverage": "national", "status": "not_found"},
        {"code": "monument_zone", "coverage": coverage, "status": "not_found" if coverage == "national"
         else "not_evaluated"}]}}
    return data


def test_site_declared():
    assert C.site_declared(_calls(r=_sited()), "r").passed
    assert not C.site_declared(_calls(r=_rank(["a"])), "r").passed  # a site given, not_evaluated
    assert not C.site_declared(_calls(r=_sited(urban_form_fit=None)), "r").passed
    assert not C.site_declared(_calls(r=_sited("permit_or_assessment_needed")), "r").passed  # names none
    named = _sited("permit_or_assessment_needed", constraints=[{"code": "natura2000"}])
    assert C.site_declared(_calls(r=named), "r").passed
    unavailable = _rank(["a"], context_used={"site": "unavailable"})
    assert not C.site_declared(_calls(r=unavailable), "r").passed
    unavailable["caveats"] = ["The site check is not available"]
    assert C.site_declared(_calls(r=unavailable), "r").passed


def test_clear_only_with_national_coverage():
    assert C.clear_only_with_national_coverage(_calls(r=_sited()), "r").passed
    assert C.clear_only_with_national_coverage(_calls(r=_sited("no_known_constraint", "national")), "r").passed
    assert not C.clear_only_with_national_coverage(_calls(r=_sited("no_known_constraint")), "r").passed


def test_same_order():
    assert C.same_order(_calls(a=_rank(["x", "y"]), b=_rank(["x", "y"])), "a", "b").passed
    assert not C.same_order(_calls(a=_rank(["x", "y"]), b=_rank(["y", "x"])), "a", "b").passed
    rescored = _rank(["x", "y"])
    rescored["measures"][1]["final_score"] = 9.0
    assert not C.same_order(_calls(a=_rank(["x", "y"]), b=rescored), "a", "b").passed


def test_constraint_applies():
    named = _sited("permit_or_assessment_needed", constraints=[{"code": "natura2000"}])
    assert C.constraint_applies(_calls(r=named), "r", "natura2000").passed
    assert not C.constraint_applies(_calls(r=_sited()), "r", "natura2000").passed
    assert not C.constraint_applies(_calls(r=_rank([])), "r", "natura2000").passed


def _placed(slugs: list[str], level: str = "buurt", **extra: Any) -> dict[str, Any]:
    data = _rank(slugs, context_used={"site": "not_evaluated", "place_need": "used"}, caveats=[], **extra)
    data["place"] = {"level": level, "area_code": "BU1", "need": {"heat": {}}, "indicators": [{}], "sources": ["x"],
                     "effect": "The top 2 is the same as without the place"}
    for m in data["measures"]:
        m["rank_without_place"] = m["rank"]
    return data


def test_place_explained():
    assert C.place_explained(_calls(r=_placed(["a"])), "r", "buurt").passed
    assert not C.place_explained(_calls(r=_placed(["a"])), "r", "gemeente").passed
    assert not C.place_explained(_calls(r={**_placed(["a"]), "place": None}), "r", "buurt").passed
    unsourced = _placed(["a"])
    unsourced["place"]["sources"] = []
    assert not C.place_explained(_calls(r=unsourced), "r", "buurt").passed
    silent = _placed(["a"])
    del silent["measures"][0]["rank_without_place"]
    assert not C.place_explained(_calls(r=silent), "r", "buurt").passed
    none = _rank(["a"], context_used={"place_need": "no_data"})
    assert C.place_explained(_calls(r=none), "r", "buurt").passed
    assert not C.place_explained(_calls(r={**none, "caveats": []}), "r", "buurt").passed
    assert not C.place_explained(_calls(r=_rank(["a"])), "r", "buurt").passed  # says nothing about the place


def test_places_that_look_alike_may_share_an_order():
    alike = _calls(a=_placed(["x", "y"]), b=_placed(["x", "y"]))
    assert C.differs_or_declares(alike, "a", "b").passed
    assert C.local_input_declared(alike, "a", "b").passed
    assert C.local_input_declared(_calls(a=_placed(["x", "y"]), b=_placed(["y", "x"])), "a", "b").passed
    one_sided = _calls(a=_placed(["x"]), b=_rank(["x"], caveats=[]))
    assert not C.differs_or_declares(one_sided, "a", "b").passed


def test_need_raises_weight():
    def place(heat: float, slugs: list[str]) -> dict[str, Any]:
        data = _rank(slugs, weights={"heat": {"weight": heat}, "cost": {"weight": 1 - heat}})
        for m in data["measures"]:
            m["contributions"][0]["value"] = 90.0 if m["slug"] == "tree" else 10.0
        return data
    cool, hot = place(0.2, ["x", "tree"]), place(0.4, ["tree", "x"])
    assert C.need_raises_weight(_calls(a=cool, b=hot), "a", "b", "heat").passed
    assert not C.need_raises_weight(_calls(a=hot, b=cool), "a", "b", "heat").passed
    assert not C.need_raises_weight(_calls(a=place(0.2, ["tree", "x"]), b=place(0.4, ["x", "tree"])), "a", "b",
                                    "heat").passed
    assert not C.need_raises_weight(_calls(a=cool, b=place(0.4, ["tree"])), "a", "b", "heat").passed


def test_goal_keeps_weight():
    def call(**w: Any) -> dict[str, list[Outcome]]:
        return _calls(r=_rank(["a"], weights={"heat": {"boosted": True, "weight_without_place": 0.3, **w}}))
    assert C.goal_keeps_weight(call(weight=0.3), "r", "heat").passed
    assert not C.goal_keeps_weight(call(weight=0.27), "r", "heat").passed
    assert not C.goal_keeps_weight(call(weight=0.3, boosted=False), "r", "heat").passed
    assert not C.goal_keeps_weight(call(weight=0.3, weight_without_place=None), "r", "heat").passed


def test_insufficient_compact():
    ok = _rank([], insufficient_data=[{"slug": "b", "name": "B", "reason": "no score for heat"}],
               insufficient_count=1)
    assert C.insufficient_compact(_calls(r=ok), "r", 100).passed
    assert not C.insufficient_compact(_calls(r=ok), "r", 10).passed  # reason too long
    assert not C.insufficient_compact(_calls(r={**ok, "insufficient_count": 2}), "r", 100).passed
    old = {**ok, "insufficient_data": [{"slug": "b", "name": "B", "reason": "x", "reasons": ["a", "b"]}]}
    assert not C.insufficient_compact(_calls(r=old), "r", 100).passed


def test_own_rules_first():
    def policy(*levels: str) -> dict[str, Any]:
        return {"requirements": [{"issuer_level": lvl} for lvl in levels], "issuer_counts": {"gemeente": 1}}

    assert C.own_rules_first(_calls(p=policy("gemeente", "gemeente", "provincie", "unknown")), "p").passed
    assert C.own_rules_first(_calls(p=policy()), "p").passed
    assert not C.own_rules_first(_calls(p=policy("provincie", "gemeente")), "p").passed
    assert not C.own_rules_first(_calls(p={"requirements": []}), "p").passed


def test_empty_reason_names_the_source():
    reason = {"code": "no_station_in_radius", "message": "...", "sources": [{"source": "bro_groundwater"}]}
    data = {"readings": [], "empty_reason": reason}
    assert C.empty_has_reason(_calls(r=data), "r", "readings", source="bro_groundwater").passed
    assert not C.empty_has_reason(_calls(r=data), "r", "readings", source="levellog").passed
    vague = {"readings": [], "empty_reason": {"code": "no_station_in_radius", "message": "...", "sources": []}}
    assert not C.empty_has_reason(_calls(r=vague), "r", "readings", source="bro_groundwater").passed


def test_sensor_counted_once():
    one = _reading("PM2.5 concentration", 2.5, station_name="SensorCommunity 68085", source="sensor_community")
    copy = _reading("PM2.5 concentration", 7.6, station_name="SamenMeten LTD_68085", source="samen_meten")
    other_param = _reading("Relative humidity", 99, station_name="SamenMeten LTD_68085", source="samen_meten")
    assert not C.sensor_counted_once(_calls(r={"readings": [one, copy]}), "r").passed
    assert C.sensor_counted_once(_calls(r={"readings": [one, other_param]}), "r").passed
    ohn = _reading("Air temperature", 9, station_name="GEO_Ohnics de-4034", source="ohnics")
    ohn_copy = _reading("Air temperature", 9, station_name="SamenMeten OHN_de-4034", source="samen_meten")
    assert not C.sensor_counted_once(_calls(r={"readings": [ohn, ohn_copy]}), "r").passed
    # Two instruments of one station come from one source: not a copy.
    assert C.sensor_counted_once(_calls(r={"readings": [one, dict(one, value=3.0)]}), "r").passed


def test_no_name_prefix():
    assert C.no_name_prefix(_calls(r={"readings": [_reading("x", 1, station_name="Luchtmeetnet A")]}), "r", "GEO_").passed
    assert not C.no_name_prefix(_calls(r={"readings": [_reading("x", 1, station_name="GEO_Luchtmeetnet A")]}),
                                "r", "GEO_").passed
    assert not C.no_name_prefix(_calls(h={"stations": [{"station_name": "GEO_x", "readings": []}]}), "h", "GEO_").passed


def test_withheld_reported():
    group = {"parameter": "Air temperature", "count": 2, "bounds": "-35 to 45", "bounds_source": "KNMI records"}
    assert C.withheld_reported(_calls(r={"readings": [], "withheld": [group]}), "r", ["Air temperature"]).passed
    assert not C.withheld_reported(_calls(r={"readings": []}), "r", ["Air temperature"]).passed
    unsourced = dict(group, bounds_source="")
    assert not C.withheld_reported(_calls(r={"withheld": [unsourced]}), "r", ["Air temperature"]).passed


def _history(*stations: list[str], **extra: Any) -> dict[str, Any]:
    data = {"period_end": "2026-12-10T12:00:00Z", "truncated": False,
            "stations": [{"station_name": f"s{i}", "readings": [{"timestamp": t} for t in ts]}
                         for i, ts in enumerate(stations)]}
    data["total_readings"] = sum(len(ts) for ts in stations)
    return {**data, **extra}


def test_history_accounted_and_keeps_newest():
    ok = _history(["2026-12-10T10:00:00Z", "2026-12-10T11:00:00Z"])
    assert C.history_accounted(_calls(h=ok), "h").passed
    assert not C.history_accounted(_calls(h=dict(ok, total_readings=5)), "h").passed
    assert not C.history_accounted(_calls(h=dict(ok, truncated=True)), "h").passed
    assert C.history_accounted(_calls(h=dict(ok, truncated=True, truncation_note="cut")), "h").passed
    assert C.history_keeps_newest(_calls(h=ok), "h", 2).passed
    old = _history(["2026-12-01T10:00:00Z"])
    assert not C.history_keeps_newest(_calls(h=old), "h", 2).passed
    assert not C.history_keeps_newest(_calls(h=_history()), "h", 2).passed


def test_size_checks():
    calls = {"a": [Outcome(True, {}, 50)], "b": [Outcome(True, {}, 60), Outcome(True, {}, 70)]}
    assert C.max_size(calls, "b", 70).passed and not C.max_size(calls, "b", 69).passed
    assert C.total_size(calls, ["a", "b"], 180).passed and not C.total_size(calls, ["a", "b"], 179).passed
    assert not C.max_size(calls, "missing", 1).passed


def test_every_check_has_a_unit_test():
    import inspect

    source = inspect.getsource(inspect.getmodule(test_size_checks))  # type: ignore[arg-type]
    untested = [name for name in C.CHECKS if f"C.{name}(" not in source]
    assert untested == []
