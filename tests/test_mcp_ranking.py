"""The ranking's arithmetic (mcp_server/ranking.py), without I/O; the place: test_mcp_place_need.py.

protects: the weights (the profile's cost row weighs the cost criterion, the goal boost,
          scaled to 1); imputation from frozen reference values; per-m2-only cost
          comparison with a deterministic price row; the fixed log anchors; contributions
          that add up; the completeness cut-off; and the properties a planner relies on:
          the same input gives the same order, adding or removing a measure never reorders
          the others, a dearer measure never ranks higher, a better score never ranks lower
fails_when: a median over the live set, a lump sum or a per-tree price creeps into the
            cost comparison, or the ranking starts to depend on which measures are present
no_claim: that the catalogue's scores are right (measure_miner computes them; #37 recompute 2026-12-11)
"""

from __future__ import annotations

import json
import random
from dataclasses import replace
from pathlib import Path
from statistics import median

import pytest

from mcp_server import ranking as R

SNAPSHOT = json.loads((Path(__file__).parent / "mcp_eval" / "catalog_snapshot.json").read_text(encoding="utf-8"))
PROFILES: dict[str, dict[str, float]] = SNAPSHOT["policy_profiles"]


def _catalog() -> list[R.MeasureInput]:
    return [
        R.MeasureInput(m["slug"], m["slug"], m["scores"],
                       R.cost_rows(c for c in SNAPSHOT["costs"] if c["slug"] == m["slug"]),
                       R.unit_prices(m["geometry_template"]), m.get("capex_cost_estimate_per_m2"))
        for m in SNAPSHOT["measures"]
    ]


def _weights(profile: str = "Balanced", goal: str | None = None) -> dict[str, R.Weight]:
    return R.resolve_weights(PROFILES[profile], goal)[0]


def _row(cost_type: str, value: float, basis: str = "per_m2", year: int | None = 2025, region: str | None = "NL",
         ) -> R.CostRow:
    return R.CostRow(cost_type, basis, value, "EUR", year, region)


def _measure(slug: str, scores: dict[str, float] | None = None, costs: list[R.CostRow] | None = None,
             **kw: object) -> R.MeasureInput:
    full = {"heat": 50, "flood": 50, "drought": 50, "biodiversity": 50}
    return R.MeasureInput(slug, slug, full if scores is None else scores,
                          [_row("capex", 100), _row("opex_annual", 5)] if costs is None else costs, **kw)  # type: ignore[arg-type]


def _order(outcome: R.RankOutcome) -> list[str]:
    return [s.measure.key for s in outcome.ranked]


# The lists as they were before the measure_miner#37 recompute of 2026-12-11 emptied them:
# the mechanisms stay, so their tests set the lists themselves.
_AUDIT_2026_12_10 = {
    ("rooftop-agriculture", "heat"): "no heat parameter on record",
    ("rooftop-agriculture", "flood"): "fewer than 2 flood parameters on record",
    ("rooftop-agriculture", "biodiversity"): "fewer than 2 biodiversity parameters on record",
    ("fen-meadow-rewetting", "flood"): "no flood parameter on record",
    ("dynamic-dune-landscape", "biodiversity"): "fewer than 2 biodiversity parameters on record",
    ("wadi-infiltration-swale", "drought"): "fewer than 2 drought parameters on record",
}
_HEAT_UNDER_REVIEW = {"heat": "heat score under review: it does not yet measure outdoor thermal comfort"}


@pytest.fixture
def old_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(R, "UNVERIFIABLE_SCORES", dict(_AUDIT_2026_12_10))


@pytest.fixture
def heat_under_review(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(R, "UNDER_REVIEW_CRITERIA", dict(_HEAT_UNDER_REVIEW))


# -- Weights ------------------------------------------------------------------------


def test_the_cost_row_of_the_profile_weighs_the_cost_criterion():
    weights, boosted, ignored = R.resolve_weights(PROFILES["Cost-efficient"], None)
    assert weights["cost"].weight == pytest.approx(3 / 7)
    assert sum(w.weight for w in weights.values()) == pytest.approx(1.0)
    assert not boosted and ignored == []


def test_a_goal_boosts_its_weight_one_and_a_half_times_then_all_scale_to_one():
    weights, boosted, _ = R.resolve_weights(PROFILES["Balanced"], "heat")
    assert boosted and weights["heat"].boosted
    assert weights["heat"].weight == pytest.approx(1.5 / 5.5)
    assert weights["flood"].weight == pytest.approx(1 / 5.5)
    assert sum(w.weight for w in weights.values()) == pytest.approx(1.0)


@pytest.mark.parametrize("goal", ["social", "economic", "cost"])
def test_a_goal_without_a_criterion_is_not_boosted(goal: str):
    weights, boosted, _ = R.resolve_weights(PROFILES["Balanced"], goal)
    assert not boosted
    assert weights == _weights("Balanced")


def test_profile_goals_without_a_criterion_are_reported_not_used():
    weights, _, ignored = R.resolve_weights({"heat": 1, "social": 2, "economic": 0}, None)
    assert set(weights) == {"heat"} and ignored == ["social"]


def test_a_profile_without_usable_weights_is_refused():
    with pytest.raises(ValueError):
        R.resolve_weights({"social": 1, "heat": 0}, None)


# -- Imputation ---------------------------------------------------------------------


def test_a_missing_score_uses_the_frozen_reference_and_says_so():
    scored = R.score_measure(_measure("x", {"heat": 70, "flood": 60, "biodiversity": 50}), _weights())
    assert isinstance(scored, R.Scored)
    drought = next(v for v in scored.values if v.criterion == "drought")
    assert drought.imputed and drought.value == R.REFERENCE_VALUES["drought"]
    assert "no score" in (drought.note or "")


@pytest.mark.usefixtures("old_audit")
def test_a_score_under_review_is_not_used_even_when_stored():
    m = _measure("rooftop-agriculture", {"heat": 52, "flood": 62, "drought": 40, "biodiversity": 72})
    result = R.score_measure(m, _weights())
    assert isinstance(result, R.Insufficient)  # three of four goals are under review
    assert set(result.missing) == {"heat", "flood", "biodiversity"}
    wadi = R.score_measure(_measure("wadi-infiltration-swale", {"heat": 30, "flood": 47, "drought": 41,
                                                                "biodiversity": 60}), _weights())
    assert isinstance(wadi, R.Scored)
    drought = next(v for v in wadi.values if v.criterion == "drought")
    assert drought.imputed and drought.value == R.REFERENCE_VALUES["drought"] and "under review" in (drought.note or "")


def test_the_unverifiable_list_is_versioned_and_names_real_goals():
    assert R.UNVERIFIABLE_LIST_VERSION and R.UNDER_REVIEW_LIST_VERSION
    assert all(goal in R.GOAL_CRITERIA for _, goal in R.UNVERIFIABLE_SCORES)
    assert all(criterion in R.CRITERIA for criterion in R.UNDER_REVIEW_CRITERIA)


def test_after_the_recompute_nothing_is_unverifiable_or_under_review():
    """measure_miner#37 (2026-12-11) removed the audited scores and redefined heat."""
    assert R.UNVERIFIABLE_SCORES == {} and R.UNDER_REVIEW_CRITERIA == {}
    scores = {m["slug"]: m["scores"] for m in SNAPSHOT["measures"]}
    assert all(goal not in scores[slug] for slug, goal in _AUDIT_2026_12_10)


def test_reference_values_are_derived_from_the_frozen_snapshot():
    """They are constants; this shows where they come from (median of the real values on 2026-12-11)."""
    assert SNAPSHOT["captured"] == R.REFERENCE_SNAPSHOT
    for goal in R.GOAL_CRITERIA:
        values = [m["scores"][goal] for m in SNAPSHOT["measures"]
                  if goal in m["scores"] and (m["slug"], goal) not in R.UNVERIFIABLE_SCORES]
        assert R.REFERENCE_VALUES[goal] == pytest.approx(median(values), abs=0.05), goal
    costs = [R.assess_cost(m.costs).value for m in _catalog() if R.assess_cost(m.costs).comparable]
    assert R.REFERENCE_VALUES["cost"] == pytest.approx(median(costs), abs=0.05)


# -- Cost ---------------------------------------------------------------------------


def test_lump_sums_are_never_compared():
    cost = R.assess_cost([_row("capex", 6552, "lump_sum"), _row("opex_annual", 20)])
    assert not cost.comparable and cost.imputed
    pocket = R.assess_cost([_row("capex", 930000, "lump_sum", region="US"), _row("capex", 180),
                            _row("opex_annual", 10)])
    assert pocket.comparable and pocket.capex == 180


def test_per_unit_prices_are_shown_with_their_unit_and_not_compared():
    cost = R.assess_cost([_row("capex", 1500, "per_unit"), _row("opex_annual", 40, "per_unit")])
    assert (cost.comparable, cost.imputed, cost.value) == (False, True, R.REFERENCE_VALUES["cost"])
    assert (cost.capex, cost.opex, cost.unit_basis, cost.price_year) == (1500, 40, "per_unit", 2025)
    assert "per_unit" in (cost.note or "")


def test_unit_prices_win_over_an_older_per_unit_row():
    prices = [R.UnitPrice("paved", 5655, 50), R.UnitPrice("green", 900, 50)]
    cost = R.assess_cost([_row("capex", 500, "per_unit")], prices)
    assert cost.price_source == "unit_prices" and cost.capex is None
    assert [p.label for p in cost.prices] == ["green", "paved"]
    assert not cost.comparable and cost.value == R.REFERENCE_VALUES["cost"]


def test_a_per_unit_row_the_catalogue_has_repriced_is_not_shown_as_the_price():
    # tree-trench on 2026-12-10: a 2025 row of 1,500 per unit, the owner's 5,945 since 12-06.
    rows = [_row("capex", 1500, "per_unit"), _row("opex_annual", 40, "per_unit")]
    cost = R.assess_cost(rows, (), 5945, "2026-12-06T10:00:00+00:00")
    assert (cost.capex, cost.opex, cost.price_source, cost.comparable) == (None, None, "under_review", False)
    assert cost.imputed and cost.value == R.REFERENCE_VALUES["cost"]
    assert "1,500" in (cost.note or "") and "5,945" in (cost.note or "") and "2026-12-06" in (cost.note or "")
    assert "budgeting" in (cost.note or "")


def test_a_per_unit_row_that_matches_the_catalogue_is_shown():
    rows = [_row("capex", 1000, "per_unit"), _row("opex_annual", 200, "per_unit")]
    assert R.assess_cost(rows, (), 1000).capex == 1000  # stormwater-planter
    assert R.assess_cost(rows, (), None).capex == 1000


def test_the_catalogue_estimate_is_only_checked_against_unit_and_metre_prices():
    # A per-m2 estimate says nothing about a lump sum or a per-m2 row (blue-roof: 400 per m2, 6,552 lump sum).
    lump = R.assess_cost([_row("capex", 6552, "lump_sum")], (), 400)
    assert lump.capex == 6552 and lump.price_source == "measure_costs"
    per_m2 = R.assess_cost([_row("capex", 120), _row("opex_annual", 5)], (), 300)
    assert per_m2.comparable and per_m2.capex == 120


def test_on_the_snapshot_no_unit_row_disagrees_with_the_catalogue_any_more():
    # On 2026-12-10 tree-trench's measure_costs row (1,500, 2025) disagreed with the owner's
    # price of 5,945; by 2026-12-11 the row itself says 5,945 (2026), so nothing is flagged.
    # The check itself: test_a_per_unit_row_the_catalogue_has_repriced_is_not_shown_as_the_price.
    repriced = {m.key for m in _catalog()
                if R.assess_cost(m.costs, m.unit_prices, m.catalogue_capex).price_source == "under_review"}
    assert repriced == set()
    trench = next(m for m in _catalog() if m.key == "tree-trench")
    assert R.assess_cost(trench.costs, trench.unit_prices, trench.catalogue_capex).capex == 5945


def test_missing_opex_does_not_make_a_measure_cheap():
    cheap_build = R.assess_cost([_row("capex", 3.3, year=2011)])
    assert cheap_build.imputed and not cheap_build.comparable
    assert cheap_build.value == R.REFERENCE_VALUES["cost"]
    assert "maintenance" in (cheap_build.note or "")


def test_the_price_row_prefers_nl_then_the_latest_year_then_the_median():
    rows = [_row("capex", 60), _row("capex", 161, year=2018, region="US"), _row("capex", 430, year=2018, region="US")]
    assert R.pick_row(rows, "capex", "per_m2").value_typical == 60  # type: ignore[union-attr]
    dated = [_row("capex", 500, year=2025), _row("capex", 66.19, year=2013), _row("capex", 90, year=None)]
    assert R.pick_row(dated, "capex", "per_m2").value_typical == 500  # type: ignore[union-attr]
    same = [_row("capex", 100), _row("capex", 140), _row("capex", 400)]
    assert R.pick_row(same, "capex", "per_m2").value_typical == 140  # type: ignore[union-attr]


def test_the_price_row_does_not_depend_on_row_order():
    rows = [_row("capex", v, year=y, region=r) for v, y, r in
            [(60, 2025, "NL"), (161, 2018, "US"), (430, 2018, "US"), (75, None, "NL"), (90, 2025, "NL")]]
    expected = R.pick_row(rows, "capex", "per_m2")
    rng = random.Random(7)
    for _ in range(20):
        rng.shuffle(rows)
        assert R.pick_row(rows, "capex", "per_m2") == expected


def test_no_comparable_catalogue_measure_sits_on_an_anchor():
    """The anchors bracket the comparable catalogue: nothing scores 0 or 100 by clamping."""
    comparable = [(m.slug, R.assess_cost(m.costs)) for m in _catalog()]
    comparable = [(slug, c) for slug, c in comparable if c.comparable]
    assert len(comparable) >= 20
    for slug, cost in comparable:
        assert 0 < cost.value < 100, slug
        assert R.COST_ANCHOR_LOW < (cost.ten_year_cost_per_m2 or 0) < R.COST_ANCHOR_HIGH, slug


def test_a_price_beyond_the_anchor_clamps_and_says_so():
    cost = R.assess_cost([_row("capex", 3000), _row("opex_annual", 10)])
    assert cost.value == 0 and "clamped" in (cost.note or "")
    assert R.cost_score(R.COST_ANCHOR_LOW) == (100.0, False)
    assert R.cost_score(R.COST_ANCHOR_HIGH) == (0.0, False)


def test_the_cost_score_falls_as_the_cost_rises():
    scores = [R.cost_score(c)[0] for c in (60, 100, 250, 600, 1500)]
    assert scores == sorted(scores, reverse=True)


# -- Scores, completeness, ranges ---------------------------------------------------


def test_contributions_add_up_to_the_final_score():
    for m in _catalog():
        result = R.score_measure(m, _weights("Heat-focused", "heat"))
        if isinstance(result, R.Scored):
            assert sum(v.contribution for v in result.values) == pytest.approx(result.final)
            assert sum(round(v.contribution, 2) for v in result.values) == pytest.approx(round(result.final, 1),
                                                                                          abs=0.5)


def test_below_sixty_percent_of_the_goal_weight_a_measure_is_not_ranked():
    only_bio = R.score_measure(_measure("riparian", {"biodiversity": 57}), _weights("Biodiversity-first"))
    assert isinstance(only_bio, R.Insufficient)
    assert only_bio.goal_completeness == pytest.approx(3 / 7)
    assert set(only_bio.missing) == {"heat", "flood", "drought"}
    three = R.score_measure(_measure("three", {"heat": 50, "flood": 50, "biodiversity": 50}), _weights())
    assert isinstance(three, R.Scored) and three.goal_completeness == pytest.approx(0.75)


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_a_missing_cost_alone_never_removes_a_measure(profile: str):
    tree = _measure("tree", costs=[_row("capex", 500, "per_unit")])
    result = R.score_measure(tree, _weights(profile))
    assert isinstance(result, R.Scored)
    assert result.goal_completeness == 1.0
    assert result.completeness == pytest.approx(1 - _weights(profile)["cost"].weight)


def test_the_band_has_a_floor_and_widens_with_imputed_weight():
    weights = _weights()
    no_heat = {"flood": 50, "drought": 50, "biodiversity": 50}
    full = R.score_measure(_measure("full", {**no_heat, "heat": 50}), weights)
    partial = R.score_measure(_measure("partial", {"heat": 50, "flood": 50, "biodiversity": 50}), weights)
    assert isinstance(full, R.Scored) and isinstance(partial, R.Scored)
    assert full.high - full.final == pytest.approx(R.BAND_FLOOR)
    assert partial.high - partial.final == pytest.approx(R.BAND_FLOOR + R.BAND_PER_MISSING * weights["drought"].weight)


@pytest.mark.usefixtures("heat_under_review")
def test_the_band_widens_with_weight_on_a_criterion_under_review():
    weights = _weights()
    no_heat = {"flood": 50, "drought": 50, "biodiversity": 50}
    full = R.score_measure(_measure("full", {**no_heat, "heat": 50}), weights)
    partial = R.score_measure(_measure("partial", {"heat": 50, "flood": 50, "biodiversity": 50}), weights)
    assert isinstance(full, R.Scored) and isinstance(partial, R.Scored)
    heat = weights["heat"].weight
    assert full.high - full.final == pytest.approx(R.BAND_FLOOR + R.BAND_PER_UNDER_REVIEW * heat)
    assert partial.high - partial.final == pytest.approx(
        R.BAND_FLOOR + R.BAND_PER_MISSING * weights["drought"].weight + R.BAND_PER_UNDER_REVIEW * heat)


def test_heat_scores_are_no_longer_flagged_under_review():
    scored = R.score_measure(_measure("roof", {"heat": 65, "flood": 50, "drought": 50, "biodiversity": 50}),
                             _weights("Heat-focused", "heat"))
    assert isinstance(scored, R.Scored)
    assert not any(v.under_review for v in scored.values)
    heat = next(v for v in scored.values if v.criterion == "heat")
    assert (heat.value, heat.imputed, heat.note) == (65, False, None)


@pytest.mark.usefixtures("heat_under_review")
def test_heat_scores_are_used_but_flagged_under_review():
    # Owner decision 2026-12-10: the MCP flags the scores of a criterion under review, it does
    # not change them (heat was such a criterion until measure_miner#37).
    scored = R.score_measure(_measure("roof", {"heat": 65, "flood": 50, "drought": 50, "biodiversity": 50}),
                             _weights("Heat-focused", "heat"))
    assert isinstance(scored, R.Scored)
    heat = next(v for v in scored.values if v.criterion == "heat")
    assert (heat.value, heat.imputed, heat.under_review) == (65, False, True)
    assert "outdoor thermal comfort" in (heat.note or "")
    assert scored.completeness == pytest.approx(1.0)
    assert not any(v.under_review for v in scored.values if v.criterion != "heat")


@pytest.mark.usefixtures("heat_under_review")
def test_an_imputed_heat_value_is_imputed_not_under_review():
    scored = R.score_measure(_measure("x", {"flood": 50, "drought": 50, "biodiversity": 50}), _weights())
    assert isinstance(scored, R.Scored)
    heat = next(v for v in scored.values if v.criterion == "heat")
    assert heat.imputed and not heat.under_review


@pytest.mark.usefixtures("heat_under_review")
def test_a_heat_led_ranking_does_not_single_out_one_measure():
    # With heat under review, the first tier of a heat-focused ranking holds more than one
    # measure: the band reflects that the heat order is not settled.
    outcome = R.rank(_catalog(), _weights("Heat-focused", "heat"))
    assert sum(1 for s in outcome.ranked if s.tier == 1) > 1


def test_the_weakest_criterion_is_the_largest_weighted_regret():
    scored = R.score_measure(_measure("x", {"heat": 90, "flood": 10, "drought": 80, "biodiversity": 70}),
                             _weights("Heat-focused"))
    assert isinstance(scored, R.Scored)
    regrets = {v.criterion: v.weight * (100 - v.value) for v in scored.values}
    assert scored.weakest == max(regrets, key=lambda k: regrets[k]) == "flood"


def test_tiers_group_overlapping_ranges_under_the_tier_leader():
    outcome = R.rank(_catalog(), _weights())
    assert outcome.ranked[0].tier == 1
    leaders: dict[int, R.Scored] = {}
    for s in outcome.ranked:
        leader = leaders.setdefault(s.tier, s)
        assert s.high >= leader.low
    assert [s.tier for s in outcome.ranked] == sorted(s.tier for s in outcome.ranked)


# -- Properties ---------------------------------------------------------------------


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_the_order_is_deterministic_whatever_the_input_order(profile: str):
    catalog = _catalog()
    expected = _order(R.rank(catalog, _weights(profile)))
    rng = random.Random(profile)
    for _ in range(5):
        shuffled = [replace(m, costs=rng.sample(list(m.costs), len(m.costs))) for m in catalog]
        rng.shuffle(shuffled)
        assert _order(R.rank(shuffled, _weights(profile))) == expected


def test_equal_scores_are_ordered_by_completeness_then_slug():
    reference = R.REFERENCE_VALUES["drought"]
    a = _measure("b-measure", {"heat": 50, "flood": 50, "drought": reference})
    b = _measure("a-measure", {"heat": 50, "flood": 50, "drought": reference})
    imputed = _measure("0-imputed", {"heat": 50, "flood": 50})  # same final, drought imputed
    weights = {"heat": R.Weight("heat", 0.4, 2, False), "flood": R.Weight("flood", 0.4, 2, False),
               "drought": R.Weight("drought", 0.2, 1, False)}
    outcome = R.rank([a, imputed, b], weights)
    assert len({round(s.final, 9) for s in outcome.ranked}) == 1
    assert _order(outcome) == ["a-measure", "b-measure", "0-imputed"]


@pytest.mark.parametrize("profile", ["Balanced", "Heat-focused", "Cost-efficient"])
def test_adding_or_removing_a_measure_never_reorders_the_others(profile: str):
    catalog, weights = _catalog(), _weights(profile)
    full = _order(R.rank(catalog, weights))
    for gone in catalog:
        rest = _order(R.rank([m for m in catalog if m is not gone], weights))
        assert rest == [k for k in full if k != gone.key]
    newcomer = _measure("zz-new", {"heat": 99, "flood": 1, "drought": 50, "biodiversity": 50})
    with_new = _order(R.rank([*catalog, newcomer], weights))
    assert [k for k in with_new if k != "zz-new"] == full


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_a_dearer_measure_never_ranks_higher(profile: str):
    catalog, weights = _catalog(), _weights(profile)
    base = {s.measure.key: s.rank for s in R.rank(catalog, weights).ranked}
    for i, m in enumerate(catalog):
        if m.key not in base:
            continue
        dearer = replace(m, costs=[replace(c, value_typical=c.value_typical * 2) if c.cost_type == "capex" else c
                                   for c in m.costs])
        ranks = {s.measure.key: s.rank for s in R.rank([*catalog[:i], dearer, *catalog[i + 1:]], weights).ranked}
        assert ranks[m.key] >= base[m.key], m.key


@pytest.mark.parametrize(("profile", "goal"), [("Heat-focused", "heat"), ("Balanced", None),
                                               ("Biodiversity-first", "biodiversity")])
def test_a_better_score_never_ranks_lower(profile: str, goal: str | None):
    catalog, weights = _catalog(), _weights(profile, goal)
    base = {s.measure.key: s.rank for s in R.rank(catalog, weights).ranked}
    for criterion in R.GOAL_CRITERIA:
        for i, m in enumerate(catalog):
            if m.key not in base or criterion not in m.scores:
                continue
            better = replace(m, scores={**m.scores, criterion: min(100, m.scores[criterion] + 10)})
            ranks = {s.measure.key: s.rank for s in R.rank([*catalog[:i], better, *catalog[i + 1:]], weights).ranked}
            assert ranks[m.key] <= base[m.key], (m.key, criterion)


def test_on_the_snapshot_the_unscored_measures_are_listed_not_ranked():
    outcome = R.rank(_catalog(), _weights())
    insufficient = {i.measure.key for i in outcome.insufficient}
    assert {"rooftop-agriculture", "fen-meadow-rewetting", "dynamic-dune-landscape",
            "riparian-buffer-wetland", "allotment-garden"} <= insufficient
    ranked = {s.measure.key for s in outcome.ranked}
    assert {"street-trees-large-canopy", "tree-trench", "green-bus-stop"} <= ranked
    assert len(ranked) + len(insufficient) == len(SNAPSHOT["measures"])


# -- Reading rows -------------------------------------------------------------------


def test_rows_from_postgrest_are_read_defensively():
    rows = R.cost_rows([{"cost_type": "capex", "value_typical": "250", "unit_basis": "per_m2", "price_year": 2025},
                        {"cost_type": "capex", "value_typical": None}, {"value_typical": 3}])
    assert rows == [R.CostRow("capex", "per_m2", 250.0, None, 2025, None)]
    assert R.unit_prices({"unit_prices": {"paved": {"capex": 5655, "opex": "50"}, "bad": 3}}) == \
        [R.UnitPrice("paved", 5655.0, 50.0)]
    assert R.unit_prices(None) == [] and R.unit_prices({"per_unit": True}) == []
    assert R.measure_scores([{"goal": "heat", "score": 40}, {"goal": "heat", "score": 30}, {"goal": None}]) == \
        {"heat": 30.0}


@pytest.mark.usefixtures("old_audit")
def test_an_unranked_measure_gets_one_short_reason():
    """2026-12-10: a limit=3 answer carried ~14 unranked measures with four long sentences each."""
    gap = R.score_measure(_measure("riparian", {"biodiversity": 57}), _weights("Biodiversity-first"))
    assert isinstance(gap, R.Insufficient)
    assert gap.short_reason == "no score for heat, flood, drought (43% of the goal weight has real scores)"
    roof = R.score_measure(_measure("rooftop-agriculture", {"heat": 52, "flood": 40, "biodiversity": 30}),
                           _weights())
    assert isinstance(roof, R.Insufficient)
    assert roof.short_reason.startswith("no score for drought; score under review for heat, flood, biodiversity")
    assert all(len(R.score_measure(m, _weights(p)).short_reason) < 200  # type: ignore[union-attr]
               for m in _catalog() for p in PROFILES
               if isinstance(R.score_measure(m, _weights(p)), R.Insufficient))


# -- Site context (information only) -------------------------------------------------


def _site_row(code: str | None = None, **extra: object) -> dict:
    return {"buurt_code": "BU03440123", "buurt_name": "Lombok-West", "gemeente_code": "GM0344",
            "gemeente_name": "Utrecht", "address_density": 4517.0, "address_density_pct": 96.6,
            "constraint_code": code, "constraint_label": None, "at_point": None, "buurt_share": None,
            "layer_coverage": None, "source": None, **extra}


def _layers(site: R.Site) -> dict[str, str]:
    return {f.code: f.status for f in site.layers}


def test_a_point_applies_only_where_it_lies_in_the_area():
    site = R.parse_site([
        _site_row(),
        _site_row("natura2000", at_point=True, buurt_share=0.4, layer_coverage="national", source="RVO / PDOK"),
        _site_row("groundwater_protection", at_point=False, buurt_share=0.2, layer_coverage="national"),
    ], "point")
    assert (site.buurt_code, site.gemeente_code, site.address_density_pct) == ("BU03440123", "GM0344", 96.6)
    # No townscape layer is loaded (migration 071 whitelists none), so it was not checked.
    assert _layers(site) == {"natura2000": "applies", "groundwater_protection": "nearby",
                             "monument_zone": "not_evaluated"}
    assert [f.code for f in site.applying] == ["natura2000"]
    assert not site.all_clear


def test_a_buurt_applies_wherever_part_of_it_lies_in_the_area():
    site = R.parse_site([_site_row(), _site_row("groundwater_protection", buurt_share=0.05)], "buurt")
    assert _layers(site)["groundwater_protection"] == "applies"
    assert site.applying[0].buurt_share == 0.05


def test_nothing_found_on_national_layers_is_not_found_and_only_then_clear(monkeypatch: pytest.MonkeyPatch):
    site = R.parse_site([_site_row()], "point")
    assert _layers(site) == {"natura2000": "not_found", "groundwater_protection": "not_found",
                             "monument_zone": "not_evaluated"}
    assert R.feasibility(site, {}) == ("not_evaluated", [])
    national = tuple(layer for layer in R.SITE_LAYERS if layer.coverage == "national")
    monkeypatch.setattr(R, "SITE_LAYERS", national)
    assert R.feasibility(R.parse_site([_site_row()], "point"), {}) == ("no_known_constraint", [])


def test_a_layer_that_is_not_loaded_is_never_reported_as_checked():
    site = R.parse_site([_site_row()], "point")
    townscape = next(f for f in site.layers if f.code == "monument_zone")
    assert (townscape.coverage, townscape.status) == ("none", "not_evaluated")


def test_the_databases_layer_list_overrides_the_defaults():
    listed = R.checked_layers([
        {"constraint_code": "natura2000", "layer_coverage": "national", "share_computed_at": "2026-12-10"},
        {"constraint_code": "protected_townscape", "layer_coverage": "national", "share_computed_at": None},
        {"constraint_code": "Natura 2000; DROP", "layer_coverage": "national", "share_computed_at": "2026-12-10"},
    ])
    assert listed == {"natura2000": ("national", True), "monument_zone": ("national", False)}
    point = R.parse_site([_site_row()], "point", listed)
    # groundwater_protection is not in the list, so it was not checked this time.
    assert {f.code: (f.coverage, f.status) for f in point.layers} == {
        "natura2000": ("national", "not_found"), "groundwater_protection": ("none", "not_evaluated"),
        "monument_zone": ("national", "not_found")}
    # For a buurt, a layer whose shares are not computed says nothing about the buurt.
    buurt = R.parse_site([_site_row()], "buurt", listed)
    assert _layers(buurt)["monument_zone"] == "not_evaluated" and _layers(buurt)["natura2000"] == "not_found"


def test_the_narrower_coverage_of_two_sources_wins():
    site = R.parse_site([_site_row("natura2000", at_point=False, layer_coverage="national"),
                         _site_row("natura2000", at_point=False, layer_coverage="partial")], "point")
    assert _layers(site)["natura2000"] == "not_evaluated"


def test_the_heritage_layer_maps_to_the_catalogue_code_and_junk_codes_are_ignored():
    site = R.parse_site([_site_row("protected_townscape", at_point=True, constraint_label="Beschermd stadsgezicht"),
                         _site_row("Natura 2000; DROP", at_point=True)], "point")
    assert [f.code for f in site.applying] == ["monument_zone"]
    assert site.applying[0].label == "Beschermd stadsgezicht"
    assert len(site.layers) == len(R.SITE_LAYERS)


def test_an_applying_constraint_needs_a_permit_whatever_the_catalogue_rule():
    """Owner decision 2026-12-10: shown as permit_or_assessment_needed, never as a block."""
    site = R.parse_site([_site_row(), _site_row("monument_zone", at_point=True, layer_coverage="partial")], "point")
    feasible, constraints = R.feasibility(site, {"monument_zone": ("incompatible", "Heritage protection zone")})
    assert feasible == "permit_or_assessment_needed"
    assert [(c.finding.code, c.compatibility, c.explanation) for c in constraints] == \
        [("monument_zone", "incompatible", "Heritage protection zone")]
    without_rule = R.feasibility(site, {})
    assert without_rule[0] == "permit_or_assessment_needed" and without_rule[1][0].compatibility is None


def test_a_protected_area_never_changes_a_score():
    """Nothing in the site section feeds score_measure: the same measure scores the same."""
    import inspect

    assert "site" not in inspect.signature(R.score_measure).parameters
    assert "site" not in inspect.signature(R.rank).parameters


@pytest.mark.parametrize(("density", "cls"), [(7013, 1), (2500, 1), (2499, 2), (1500, 2), (1000, 3), (999, 4),
                                              (500, 4), (499, 5), (0, 5)])
def test_urbanity_follows_the_cbs_address_density_classes(density: float, cls: int):
    assert R.urbanity(density)[0] == cls  # type: ignore[index]


def test_urbanity_needs_a_density():
    assert R.urbanity(None) is None and R.urbanity(-1) is None


@pytest.mark.parametrize(("tags", "density", "fit"), [
    ("{urban,inner_city}", 4517, "fits"),
    ("{suburban,rural}", 4517, "unlikely_fit"),
    ("{suburban,rural}", 700, "fits"),
    ("{urban,inner_city}", 300, "unlikely_fit"),
    ("{suburban,park,new_development}", 1200, "fits"),
    ("{industrial,commercial}", 4517, "unknown"),  # land use, not density
    ("flat_roof", 4517, "unknown"),  # a site type says nothing about the buurt
    (None, 4517, "unknown"),
    ("{urban}", None, "unknown"),
    (["urban", "suburban"], 1200, "fits"),
])
def test_urban_form_fit_is_a_labelled_heuristic(tags: object, density: float | None, fit: str):
    got, reason = R.urban_form_fit(tags, "street", density)
    assert got == fit
    assert reason


def test_the_reason_names_the_tags_and_the_density():
    fit, reason = R.urban_form_fit("{suburban,rural}", "street", 4517)
    assert fit == "unlikely_fit"
    assert "suburban, rural" in reason and "CBS class 1" in reason and "4,517" in reason
    # Every tag is named, also the ones that say nothing about density.
    assert "suburban, park, new_development" in R.urban_form_fit("{suburban,park,new_development}", "site", 4517)[1]
