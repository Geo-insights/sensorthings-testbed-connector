"""rank-v3's place part (mcp_server/place_need.py), without I/O, on the real catalogue and real places.

protects: what the owner decided on 2026-12-12 (the order differs per place) and what keeps it
          honest: the median buurt and a place without data get exactly the plain order; a higher
          need never lowers the measure that answers it best; the effects stay within their bounds;
          no place drops a measure or lifts one through its surface; and the score of a measure
          does not depend on the other measures
fails_when: a place can remove a measure, a missing value counts as a low need, the goal asked for
            is muted, the surface term becomes a bonus, or a measure enters the catalogue without
            a decision on the surface it needs
no_claim: that the need and surface choices are right for every street (they are the owner's to
          sign off: SURFACE_LIST_VERSION), nor that the national models match the site
"""

from __future__ import annotations

import itertools
import json
import random
from dataclasses import replace
from pathlib import Path

import pytest

from mcp_server import place_need as P
from mcp_server import ranking as R

_EVAL = Path(__file__).parent / "mcp_eval"
CATALOG = json.loads((_EVAL / "catalog_snapshot.json").read_text(encoding="utf-8"))
PLACES = json.loads((_EVAL / "place_need_snapshot.json").read_text(encoding="utf-8"))
MEASURES = [
    R.MeasureInput(m["slug"], m["slug"], m["scores"],
                   R.cost_rows(c for c in CATALOG["costs"] if c["slug"] == m["slug"]),
                   R.unit_prices(m["geometry_template"]), m.get("capex_cost_estimate_per_m2"))
    for m in CATALOG["measures"]
]
PROFILES: dict[str, dict[str, float]] = CATALOG["policy_profiles"]
CODES = sorted(c for parts in P.NEED_INDICATORS.values() for c, _ in parts)
ALL_CODES = (*CODES, "paved_pct", "open_ground_pct")

Values = dict[str, tuple[float | None, float | None]]  # indicator -> (value, percentile)


def _place(values: Values, level: str = "buurt") -> P.Place | None:
    head = {"level": level, "area_code": "BU1", "area_name": "X", "buurt_count": 1, "residents": 1000,
            "indicator": None}
    return P.parse([head] + [{**head, "indicator": k, "value": v, "pct": p} for k, (v, p) in values.items()])


def _neutral(**changes: tuple[float | None, float | None]) -> P.Place | None:
    """The median buurt: every need at 50, both surfaces at the reference."""
    values: Values = dict.fromkeys(CODES, (1.0, 50.0))
    values |= {"paved_pct": (P.SURFACE_REFERENCE["paved"], 50.0),
               "open_ground_pct": (P.SURFACE_REFERENCE["open_ground"], 50.0)}
    return _place({**values, **changes})


def _random_values(rng: random.Random) -> Values:
    return {c: (rng.uniform(0, 60), rng.uniform(0, 100)) for c in ALL_CODES}


def _real(code: str) -> P.Place:
    level = "gemeente" if code.startswith("GM") else "buurt"
    entry = PLACES["gemeenten" if level == "gemeente" else "buurten"][code]
    place = _place({k: (v[0], v[1]) for k, v in entry["values"].items()}, level)
    assert place is not None
    return place


def _rank(place: P.Place | None, profile: str = "Balanced", goal: str | None = None,
          measures: list[R.MeasureInput] | None = None) -> R.RankOutcome:
    weights = R.resolve_weights(PROFILES[profile], goal)[0]
    weights, total = P.localise(weights, P.needs(place), goal)
    return R.rank(measures or MEASURES, weights, {s: t.points for s, t in P.surface_terms(place, total).items()})


def _plain(profile: str = "Balanced", goal: str | None = None) -> R.RankOutcome:
    return R.rank(MEASURES, R.resolve_weights(PROFILES[profile], goal)[0])


def _result(outcome: R.RankOutcome) -> list[tuple[str, float, int]]:
    return [(s.measure.key, s.final, s.tier) for s in outcome.ranked]


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_no_data_and_the_median_buurt_give_exactly_the_plain_order(profile: str):
    for goal in (None, "heat", "flood"):
        plain = _result(_plain(profile, goal))
        assert _result(_rank(None, profile, goal)) == plain
        assert _result(_rank(_neutral(), profile, goal)) == plain


def test_parse_finds_no_place_without_an_area_or_values():
    assert P.parse([]) is None
    assert P.parse([{"level": "none", "indicator": None}]) is None
    assert P.parse([{"level": "buurt", "area_code": "BU1", "indicator": None}]) is None
    assert _place({"pet_mean_c": (None, None)}) is None
    assert P.data_status(None) == "no_data"
    assert P.data_status(_neutral()) == "used"
    assert P.data_status(_neutral(uhi_mean_c=(None, None))) == "partly_used"
    assert P.data_status(_place({"green_pct": (20.0, 40.0)})) == "no_data"  # no part of the method


def test_need_is_a_percentile_and_trees_count_the_other_way():
    hot = P.needs(_neutral(pet_mean_c=(40.0, 90.0), uhi_mean_c=(2.0, 100.0), canopy_pct=(2.0, 10.0)))
    assert hot["heat"].percentile == 95 and hot["biodiversity"].percentile == 90
    assert hot["flood"].multiplier == pytest.approx(1)
    # Per indicator, so that flipping one direction cannot hide behind the others.
    for code, criterion, high_is_need in (("pet_mean_c", "heat", True), ("uhi_mean_c", "heat", True),
                                          ("sealed_pct", "flood", True),
                                          ("rain_flooded_buildings_pct", "flood", True),
                                          ("canopy_pct", "biodiversity", False)):
        for pct in (10.0, 90.0):
            need = P.needs(_neutral(**{code: (1.0, pct)}))[criterion]
            assert (need.multiplier > 1) == ((pct > 50) == high_is_need), (code, pct)
    # One of the two heat maps missing: the other one counts alone, not half.
    one = P.needs(_neutral(pet_mean_c=(40.0, 90.0), uhi_mean_c=(None, None)))["heat"]
    assert one.percentile == 90 and one.based_on == ("pet_mean_c",) and one.missing == ("uhi_mean_c",)
    # A missing value is neutral, never a low need.
    missing = P.needs(_neutral(canopy_pct=(None, None)))["biodiversity"]
    assert missing.percentile is None and missing.multiplier == 1


def test_the_multipliers_are_bounded():
    low, high = (_neutral(**dict.fromkeys(CODES, (0.0, p))) for p in (0.0, 100.0))
    for place in (low, high):
        for n in P.needs(place).values():
            assert 1 / P.NEED_FACTOR - 1e-9 <= n.multiplier <= P.NEED_FACTOR + 1e-9
    assert P.needs(low)["heat"].multiplier == pytest.approx(1 / P.NEED_FACTOR)
    assert P.needs(high)["heat"].multiplier == pytest.approx(P.NEED_FACTOR)


def test_the_goal_asked_for_never_weighs_less_than_without_the_place():
    """The weight, not only the multiplier: other high needs may not mute the question either."""
    rng = random.Random(3)
    held = 0
    for profile, goal in itertools.product(PROFILES, R.GOAL_CRITERIA):
        plain, boosted, _ = R.resolve_weights(PROFILES[profile], goal)
        for _ in range(40):
            place = _place(_random_values(rng))
            local, total = P.localise(plain, P.needs(place), goal if boosted else None)
            assert sum(w.weight for w in local.values()) == pytest.approx(1)
            assert 1 / P.NEED_FACTOR - 1e-9 <= total <= P.NEED_FACTOR + 1e-9
            if not boosted:
                assert not any(w.goal_held for w in local.values())
                continue
            assert local[goal].weight >= plain[goal].weight - 1e-9, (profile, goal)
            own = P.needs(place)[goal].multiplier if goal in P.NEED_INDICATORS else 1.0
            assert local[goal].goal_held == (local[goal].multiplier > own)
            held += local[goal].goal_held
            if not local[goal].goal_held:
                assert local[goal].multiplier == own
    assert held > 50  # the case was exercised


def test_the_weights_stay_shares_of_one_and_a_profiles_priority_stands():
    """A criterion a profile weighs 3x stays ahead of one it weighs 1x, whatever the place."""
    for profile, (heat, flood, trees) in itertools.product(PROFILES, itertools.product((0.0, 50.0, 100.0), repeat=3)):
        place = _neutral(pet_mean_c=(1.0, heat), uhi_mean_c=(1.0, heat), sealed_pct=(1.0, flood),
                         rain_flooded_buildings_pct=(1.0, flood), canopy_pct=(1.0, trees))
        plain = R.resolve_weights(PROFILES[profile], None)[0]
        local, _ = P.localise(plain, P.needs(place))
        assert sum(w.weight for w in local.values()) == pytest.approx(1)
        assert {c: w.without_place for c, w in local.items()} == pytest.approx({c: w.weight for c, w in plain.items()})
        for a, b in itertools.permutations(plain, 2):
            if plain[a].weight >= 3 * plain[b].weight:
                assert local[a].weight > local[b].weight


def test_a_higher_need_never_lowers_the_measure_that_answers_it_best():
    """Whatever the rest of the place: the top scorer on heat never falls when only heat rises."""
    rng = random.Random(7)
    plain = _plain()
    best = max((s.measure for s in plain.ranked), key=lambda m: float(m.scores.get("heat") or 0)).key
    for _ in range(60):
        values = _random_values(rng)
        ranks = [next(s.rank for s in _rank(_place({**values, "pet_mean_c": (1.0, pct),
                                                    "uhi_mean_c": (1.0, pct)})).ranked if s.measure.key == best)
                 for pct in (0.0, 25.0, 50.0, 75.0, 100.0)]
        assert ranks == sorted(ranks, reverse=True), values


def test_a_place_never_changes_which_measures_are_ranked():
    """Also not through the completeness gate: it uses the weights before the place."""
    rng = random.Random(11)
    for profile in PROFILES:
        plain = _plain(profile)
        want = {s.measure.key for s in plain.ranked}, {i.measure.key for i in plain.insufficient}
        for _ in range(20):
            got = _rank(_place(_random_values(rng)), profile)
            assert ({s.measure.key for s in got.ranked}, {i.measure.key for i in got.insufficient}) == want


def test_the_surface_term_only_deducts_and_is_bounded():
    none = P.surface_terms(_neutral(paved_pct=(0.0, 0.0), open_ground_pct=(0.0, 0.0)), 1.0)
    assert {t.points for t in none.values()} == {-P.SURFACE_POINTS}
    plenty = P.surface_terms(_neutral(paved_pct=(90.0, 100.0), open_ground_pct=(90.0, 100.0)), 1.0)
    assert {t.points for t in plenty.values()} == {0.0}
    half = P.surface_terms(_neutral(paved_pct=(P.SURFACE_REFERENCE["paved"] / 2, 10.0)), 1.0)
    assert half["tree-trench"].points == pytest.approx(-P.SURFACE_POINTS / 2)
    assert half["tree-trench"].note == ("needs paved ground: 16% of the land here, scarcer than in the median Dutch "
                                        "buurt (33%)")
    assert half["rain-garden"].points == 0
    assert ", more than in" in plenty["tree-trench"].note
    # 32.8% and 33% read the same, so the text must not call one scarcer than the other.
    close = P.surface_terms(_neutral(paved_pct=(32.768, 50.0)), 1.0)["tree-trench"]
    assert close.points < 0 and "33% of the land here, about as much as in the median Dutch buurt (33%)" in close.note
    assert "street-trees-large-canopy" not in none  # fits in paving and in a verge
    unknown = P.surface_terms(_neutral(paved_pct=(None, None)), 1.0)
    assert "tree-trench" not in unknown and "rain-garden" in unknown
    assert P.surface_terms(None, 1.0) == {}


def test_a_municipalitys_share_is_not_given_as_its_land():
    """Zandvoort: 29% open ground around the average resident, 91% of the municipality's land."""
    place = _place({"open_ground_pct": (29.0, 20.0), "paved_pct": (40.0, 70.0)}, "gemeente")
    note = P.surface_terms(place, 1.0)["rain-garden"].note
    assert "29% of the land in the average resident's buurt, scarcer than" in note and "land here" not in note


def test_a_deduction_never_takes_a_score_below_zero_and_is_never_a_bonus():
    measure = replace(MEASURES[0], scores=dict.fromkeys(R.GOAL_CRITERIA, 1), slug="tree-trench", costs=[])
    weights = R.resolve_weights(PROFILES["Balanced"], None)[0]
    scored = R.score_measure(measure, weights, {"tree-trench": -1000.0})
    assert isinstance(scored, R.Scored) and scored.final == 0
    assert sum(v.contribution for v in scored.values) + scored.deduction == pytest.approx(0)
    raised = R.score_measure(measure, weights, {"tree-trench": 25.0})
    assert isinstance(raised, R.Scored) and raised.deduction == 0


def test_a_score_does_not_depend_on_the_other_measures():
    place = _real("BU03440123")
    full = {k: f for k, f, _ in _result(_rank(place))}
    for drop in list(full)[:5]:
        rest = _rank(place, measures=[m for m in MEASURES if m.key != drop])
        assert {k: f for k, f, _ in _result(rest)} == {k: f for k, f in full.items() if k != drop}


def test_every_rankable_measure_has_a_decision_on_its_surface():
    assert not set(P.MEASURE_SURFACE) & P.NO_SURFACE
    known = {m["slug"] for m in CATALOG["measures"]}
    assert set(P.MEASURE_SURFACE) | P.NO_SURFACE <= known, "a slug that is not in the catalogue"
    ranked = {s.measure.key for profile in PROFILES for s in _plain(profile).ranked}
    assert ranked <= set(P.MEASURE_SURFACE) | P.NO_SURFACE, "decide which surface it needs (place_need.py)"


def test_needs_are_criteria_of_the_ranking():
    assert set(P.NEED_INDICATORS) <= set(R.GOAL_CRITERIA)


def test_real_places_get_their_own_order():
    """Owner decision 2026-12-12: 19th-century city streets against a leafy suburb."""
    lombok, bilthoven = _rank(_real("BU03440123")), _rank(_real("BU03100601"))
    assert [s.measure.key for s in lombok.ranked][:5] != [s.measure.key for s in bilthoven.ranked][:5]
    city, suburb = ({s.measure.key: s.rank for s in o.ranked} for o in (lombok, bilthoven))
    # Paving to take out in the city, ground for a pond in the suburb.
    assert city["tree-trench"] < suburb["tree-trench"]
    assert suburb["retention-pond"] < city["retention-pond"]
    here, there = P.needs(_real("BU03440123")), P.needs(_real("BU03100601"))
    assert here["heat"].multiplier > 1 > there["heat"].multiplier
    assert here["flood"].multiplier > 1.3  # Lombok is sealed and floods
    assert there["biodiversity"].multiplier < 0.7  # Bilthoven is under trees


def test_the_effect_sentence_is_true():
    plain = _plain()
    assert P.effect(plain, plain) == "The top 10 is the same as without the place"
    said = P.effect(_rank(_real("BU03440123")), plain)
    top = [s.measure.key for s in _rank(_real("BU03440123")).ranked][:10], [s.measure.key for s in plain.ranked][:10]
    entered, left = [k for k in top[0] if k not in top[1]], [k for k in top[1] if k not in top[0]]
    assert entered and f"in: {', '.join(entered)}; out: {', '.join(left)}. Largest moves among the measures in either top 10: " in said


def test_the_effect_sentence_names_the_largest_moves():
    """Amsterdam with biodiversity first: the same ten measures, and pollinator-meadow falls from 3 to 10."""
    plain, here = _plain("Biodiversity-first"), _rank(_real("GM0363"), "Biodiversity-first")
    before, now = ({s.measure.key: s.rank for s in o.ranked} for o in (plain, here))
    said = P.effect(here, plain)
    assert "in a different order" in said and "neighbours" not in said
    biggest = max((k for k in now if min(now[k], before[k]) <= 10), key=lambda k: abs(now[k] - before[k]))
    assert f"{biggest} from {before[biggest]} to {now[biggest]}" in said
    assert abs(now[biggest] - before[biggest]) > 1


def test_the_effect_sentence_calls_a_swap_of_neighbours_just_that():
    plain = _plain()
    swapped = R.RankOutcome(ranked=[replace(s) for s in plain.ranked], insufficient=[])
    swapped.ranked[0], swapped.ranked[1] = swapped.ranked[1], swapped.ranked[0]
    swapped.ranked[0].rank, swapped.ranked[1].rank = 1, 2
    assert P.effect(swapped, plain).endswith("in a different order; only neighbours swapped places")


def test_where_every_need_is_low_the_criteria_without_need_data_gain():
    """What the release note and the scoring text say: the greatest need does not always gain."""
    # The needs of BU00141100 (Groningen): heat 31.8, flood 27.3, biodiversity 10.2.
    low = _neutral(pet_mean_c=(40.0, 31.8), uhi_mean_c=(1.0, 31.8), sealed_pct=(30.0, 27.3),
                   rain_flooded_buildings_pct=(1.0, 27.3), canopy_pct=(40.0, 89.8))
    weights, _ = P.localise(R.resolve_weights(PROFILES["Balanced"], None)[0], P.needs(low))
    assert weights["heat"].multiplier == max(weights[c].multiplier for c in P.NEED_INDICATORS) < 1
    assert weights["heat"].weight < 0.2 < min(weights["drought"].weight, weights["cost"].weight)  # 0.2 = plain


def test_a_municipality_names_the_facts_it_knows_for_part_of_its_residents():
    """Diemen: 4 of its 27 inhabited buurten have no cloudburst figure."""
    place = _real("GM0344")
    assert P.thinly_covered(place) == []
    rain = replace(place.indicators["rain_flooded_buildings_pct"], residents_covered=0.883)
    thin = replace(place, indicators={**place.indicators, rain.code: rain})
    assert P.thinly_covered(thin) == [rain]
