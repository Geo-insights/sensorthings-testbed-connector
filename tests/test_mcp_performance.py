"""One value per performance parameter (mcp_server/performance.py), on rows as production has them."""

from __future__ import annotations

import itertools
from typing import Any

import pytest

from mcp_server.performance import classify_cooling, performance_params, range_text

KEY = "retention_capacity_mm"
COOLING = "cooling_effect_deg_c"


def row(value: float | None, confidence: str = "medium", *, key: str = KEY, low: float | None = None,
        high: float | None = None, region: str | None = None, country: str | None = None, title: str | None = None,
        day: str = "2026-09-17", target: str | None = None, excerpt: str | None = None,
        rid: str = "") -> dict[str, Any]:
    conditions = {"region": region, "target": target, "_source_excerpt": excerpt}
    return {
        "id": rid or f"{key}-{value}-{confidence}-{day}", "parameter_key": key, "value_typical": value,
        "value_min": low, "value_max": high, "confidence": confidence, "created_at": f"{day}T09:31:46+00:00",
        "conditions": {k: v for k, v in conditions.items() if v} or None,
        "measure_evidence": {"title": title, "country": country} if title or country else None,
        "parameter_units": {"unit_symbol": "mm" if key == KEY else "°C", "display_name": key},
    }


def test_dutch_source_wins_at_equal_confidence_and_the_other_stays_visible():
    [p] = performance_params([
        row(150, low=150, high=300, region="US", country="United States", title="NPDES"),
        row(20, low=15, high=30, country="NL", title="MVP estimates", day="2026-02-27"),
    ])
    assert (p.value_typical, p.value_min, p.value_max, p.decided_by) == (20, 15, 30, "dutch_source")
    assert (p.region, p.source) == ("NL", "MVP estimates")
    assert [(o.value_typical, o.region, o.source) for o in p.other_values] == [(150, "US", "NPDES")]


def test_confidence_comes_before_region():
    [p] = performance_params([row(2.0, "medium", country="NL"), row(1.7, "high", region="US")])
    assert (p.value_typical, p.decided_by) == (1.7, "confidence")


def test_latest_day_then_median():
    [p] = performance_params([row(10, day="2026-09-14"), row(30, day="2026-09-15")])
    assert (p.value_typical, p.decided_by) == (30, "latest")
    [p] = performance_params([row(10), row(30), row(80), row(5, "low")])
    assert (p.value_typical, p.value_min, p.value_max, p.decided_by) == (30, 10, 80, "median")
    assert sorted(o.value_typical for o in p.other_values) == [5, 10, 30, 80]


def test_one_row_is_passed_on_as_it_is():
    [p] = performance_params([row(None, low=2, high=4)])
    assert (p.value_typical, p.value_min, p.value_max, p.decided_by) == (None, 2, 4, "single_source")
    assert p.other_values == []


def test_rows_that_say_the_same_give_that_value_once():
    [p] = performance_params([row(20, low=15, high=30, rid="a"), row(20, low=15, high=30, rid="b")])
    assert (p.value_typical, p.value_min, p.value_max, p.other_values) == (20, 15, 30, [])


def test_sources_that_agree_are_both_named():
    [p] = performance_params([row(20, title="A", country="NL", rid="a"), row(20, title="B", country="NL", rid="b")])
    assert (p.value_typical, p.region, p.source) == (20, "NL", None)
    assert [(o.value_typical, o.source) for o in p.other_values] == [(20, "A"), (20, "B")]


def test_a_median_names_no_source():
    # 20 is in neither sentence of source A.
    [p] = performance_params([row(10, title="A"), row(30, title="A")])
    assert (p.value_typical, p.source, p.decided_by) == (20, None, "median")
    assert [o.source for o in p.other_values] == ["A", "A"]


def test_the_unit_comes_from_any_row_of_the_parameter():
    # Tree trench on production: the literature coefficient that wins has no unit.
    winner = {**row(2.51, "literature_coefficient", key=COOLING), "parameter_units": None}
    [p] = performance_params([winner, row(1.5, "low", key=COOLING)])
    assert (p.value_typical, p.unit, p.display_name) == (2.51, "°C", COOLING)


@pytest.mark.parametrize("order", list(itertools.permutations(["NaN", 5, 7])))
def test_nan_and_infinity_count_as_missing(order):
    [p] = performance_params([*(row(v) for v in order), row("Infinity", "high")])  # type: ignore[arg-type]
    assert (p.value_typical, p.value_min, p.value_max) == (6, 5, 7)


@pytest.mark.parametrize(("low", "high", "typical", "text"), [
    (127, 152.4, None, "127 to 152.4 mm"), (None, 11.1, None, "up to 11.1 mm"), (5, None, None, "at least 5 mm"),
    (1, 3, 2, None),
])
def test_range_text(low, high, typical, text):
    [p] = performance_params([row(typical, low=low, high=high)])
    assert range_text(p) == text


def test_rows_without_a_number_are_dropped():
    assert performance_params([row(None)]) == []
    [p] = performance_params([row(None, "high"), row(12, "low")])
    assert (p.value_typical, p.decided_by) == (12, "single_source")


def test_green_roof_cooling_is_split_by_what_gets_cooler():
    # The extensive green roof on production, 2026-12-12: eight rows under one key.
    roof = "Using Green Roofs to Reduce Heat Islands"
    rows = [
        row(1.5, key=COOLING, low=0.5, high=2.5, country="NL", day="2026-02-27", title="MVP estimates"),
        row(13.33, "high", key=COOLING, country="USA", title=roof,
            excerpt="The surface temperature of green roofs can be 56°F lower than those of conventional roofs"),
        row(15, "high", key=COOLING, country="USA", title=roof, excerpt="and lower indoor air temperature by 27°F"),
        row(17.375, "high", key=COOLING, low=17, high=17.75, region="DE", title="Leitfaden Dachbegrünung"),
        row(None, "high", key=COOLING, high=11.1, country="USA", title=roof, target="nearby_air"),
    ]
    by_key = {p.parameter_key: p for p in performance_params(rows)}
    assert sorted(by_key) == ["cooling_effect_deg_c", "cooling_effect_deg_c_unverified",
                              "indoor_temperature_reduction_deg_c", "surface_temperature_reduction_deg_c"]
    assert by_key[COOLING].value_typical == 1.5
    assert by_key["surface_temperature_reduction_deg_c"].display_name == "Surface temperature reduction"
    # 17.4 degrees (of what, it does not say) and "up to 11.1" of nearby air: both too large for
    # outdoor air, so kept apart rather than called air cooling.
    assert by_key["cooling_effect_deg_c_unverified"].decided_by == "median"


@pytest.mark.parametrize(("value", "target", "excerpt", "expected"), [
    (1.5, None, None, "air"), (6.0, None, None, "air"), (6.1, None, None, "unverified"),
    (15, "indoor_air", None, "indoor"), (4, "surface", None, "surface"),
    (3, None, "a lower Surface Temperature", "surface"), (None, None, None, "air"),
])
def test_classify_cooling(value, target, excerpt, expected):
    assert classify_cooling(value, target, excerpt) == expected


def test_the_answer_does_not_depend_on_row_order():
    rows = [row(10, rid="a"), row(30, rid="b"), row(20, "low", rid="c"), row(1.7, "high", key=COOLING, rid="d")]
    answers = {str(performance_params(p)) for p in itertools.permutations(rows)}
    assert len(answers) == 1


def test_a_mined_row_from_before_the_citation_fix_names_no_source():
    # 3.9 degrees for grass pavers cites a page without any temperature.
    mined = row(3.9, key=COOLING, region="US", country="Philadelphia, USA", title="4.2 Porous Surfaces")
    mined["methodology"] = "measure_miner_llm_extraction"
    [p] = performance_params([mined])
    assert (p.value_typical, p.region, p.source) == (3.9, "US", None)
    del mined["conditions"]  # the country is the citation's too
    [p] = performance_params([mined])
    assert p.region is None
    [p] = performance_params([{**mined, "created_at": "2026-12-20T00:00:00+00:00"}])
    assert (p.region, p.source) == ("Philadelphia, USA", "4.2 Porous Surfaces")


def mined_row(value: float, confidence: str, **kwargs: Any) -> dict[str, Any]:
    return {**row(value, confidence, **kwargs), "methodology": "measure_miner_llm_extraction"}


def test_an_uncited_mined_value_counts_and_shows_as_low_at_most():
    # Iust's MCP test 2026-12-24: the extensive green roof's noise rows on production. 40 dB
    # (sound insulation of the roof build-up, from a stormwater manual) was "high" without a
    # source and beat Hamburg's 6 dB; as two "low" rows the later one wins.
    noise = "noise_reduction_db"
    rows = [
        mined_row(40.0, "high", key=noise, region="CA", title="Design criteria for green roofs", day="2026-10-15"),
        mined_row(6, "medium", key=noise, low=5, high=46, region="DE", title="Hamburg Leitfaden", day="2026-10-26"),
    ]
    [p] = performance_params(rows)
    assert (p.value_typical, p.confidence, p.decided_by, p.source) == (6, "low", "latest", None)
    assert [(o.value_typical, o.confidence) for o in p.other_values] == [(40.0, "low")]


@pytest.mark.parametrize(("stored", "shown"), [
    ("high", "low"), ("medium", "low"), ("literature_coefficient", "low"), ("low", "low"),
    ("estimated", "estimated"), (None, None), ("unknown", "unknown"),
])
def test_uncited_confidence(stored, shown):
    [p] = performance_params([mined_row(3.0, stored)])
    assert p.confidence == shown


def test_a_cited_value_keeps_its_confidence_and_beats_an_uncited_one():
    # Mined after the citation fix, or not mined at all: the stored confidence stands.
    later = mined_row(2.0, "high", day="2026-12-20")
    entered = row(9.0, "medium", country="NL", title="MVP estimates")
    [p] = performance_params([later, mined_row(5.0, "high")])
    assert (p.value_typical, p.confidence, p.decided_by) == (2.0, "high", "confidence")
    [p] = performance_params([entered, mined_row(5.0, "high")])
    assert (p.value_typical, p.confidence, p.decided_by) == (9.0, "medium", "confidence")


def test_bad_embeds_and_numbers_do_not_break_the_answer():
    bad = {"parameter_key": KEY, "value_typical": "20.5", "conditions": "x", "measure_evidence": [],
           "parameter_units": None}
    [p] = performance_params([bad])
    assert (p.value_typical, p.unit, p.region, p.source) == (20.5, None, None, None)
