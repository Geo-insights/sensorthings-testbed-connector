"""Tests for mcp_server/plausibility.py: bounds, outlier rule, station identity.

protects: every bound and outlier threshold is keyed by a real parameter name and carries
          its source; the limits behave as documented at and around the edges; twin and
          prefix handling match production's Thing names (2026-12-10)
fails_when: a bound is keyed by a name no reading carries (so it silently never applies),
            a number loses its source, or an edge case flips
no_claim: that the bounds are the best possible ones (their sources are in the module)
"""

from __future__ import annotations

import pytest

from app.sta.canonical import CanonicalDatastream
from mcp_server import plausibility as p

DISPLAY_NAMES = {m.meta.display_name for m in CanonicalDatastream}


def test_every_bound_and_rule_names_a_real_parameter_and_a_source() -> None:
    for name, bounds in p.BOUNDS.items():
        assert name in DISPLAY_NAMES, name
        assert len(bounds.source) > 20, name
        assert bounds.low is not None or bounds.high is not None, name
        if bounds.low is not None and bounds.high is not None:
            assert bounds.low < bounds.high, name
    for name, rule in p.OUTLIER_RULES.items():
        assert name in DISPLAY_NAMES, name
        assert len(rule.source) > 20, name
        assert rule.max_abs_diff > 0
        assert rule.max_ratio is None or rule.max_ratio > 1
    for name, tolerance in p.REFERENCE_TOLERANCE.items():
        assert name in DISPLAY_NAMES, name
        assert "2008/50/EC" in tolerance.source, name
        assert p.BOUNDS[name].low == 0.0 and tolerance.below_zero > 0, name


@pytest.mark.parametrize(("parameter", "value", "source", "broken"), [
    # Luchtmeetnet De Zilk-Vogelaarsdreef, 2026-12-10: measurement noise around zero, not a fault.
    ("Sulfur dioxide", -0.08, "luchtmeetnet", False),
    ("PM10 concentration", -5.8, "luchtmeetnet", False),   # 2026-11-26; within 25% of 50 µg/m³
    ("PM10 concentration", -12.5, "luchtmeetnet", False),  # the edge is inside
    ("PM10 concentration", -12.6, "luchtmeetnet", True),
    ("Sulfur dioxide", -0.08, "sensor_community", True),   # the allowance is for official stations only
    ("Ammonia", -0.1, "luchtmeetnet", True),               # no EU limit value, so no allowance
    ("Precipitation", -0.1, "knmi_weather", True),
])
def test_official_stations_may_read_just_below_zero(parameter: str, value: float, source: str, broken: bool) -> None:
    assert (p.out_of_bounds(parameter, value, source) is not None) is broken
    assert (p.below_zero_detail(parameter, value, source) is not None) is (not broken)


def test_below_zero_detail_says_about_zero_and_cites_the_directive() -> None:
    detail = p.below_zero_detail("Sulfur dioxide", -0.08, "luchtmeetnet")
    assert detail is not None
    assert "about zero" in detail and "2008/50/EC" in detail and "52.5" in detail
    assert p.below_zero_detail("Sulfur dioxide", 3.0, "luchtmeetnet") is None


@pytest.mark.parametrize(("parameter", "value", "broken"), [
    ("Air temperature", -142.51, True),   # Sensor.Community 68085, 2026-12-10
    ("Air temperature", -35.0, False),    # edges are inside
    ("Air temperature", 45.0, False),
    ("Air temperature", 45.01, True),
    ("Air pressure", 656.83, True),
    ("Air pressure", 1013.25, False),
    ("PM2.5 concentration", 226.7, False),  # high, but possible: an outlier question, not a bound
    ("PM2.5 concentration", -0.1, True),
    ("PM10 concentration", 1000.5, True),
    ("Noise level (LAeq)", 5.0, True),      # Sensor.Community 66535
    ("Relative humidity", 100, False),
    ("Relative humidity", 100.5, True),
    ("Wind speed", 250.0, False),           # no upper bound with a source: not checked
    ("Wind speed", -1.0, True),
    ("Groundwater level", -50.0, False),    # no bounds: never withheld
])
def test_out_of_bounds(parameter: str, value: float, broken: bool) -> None:
    assert (p.out_of_bounds(parameter, value) is not None) is broken


@pytest.mark.parametrize("value", ["n/a", None, True])
def test_non_numeric_values_are_not_judged(value: object) -> None:
    assert p.out_of_bounds("Air temperature", value) is None


def test_bounds_text() -> None:
    assert p.bounds_text(p.BOUNDS["Air temperature"]) == "-35 to 45"
    assert p.bounds_text(p.BOUNDS["Ozone"]) == "0 to +inf"


@pytest.mark.parametrize(("parameter", "value", "reference", "flagged"), [
    # PM: both more than 10 µg/m³ and more than 5 times the median away.
    ("PM2.5 concentration", 226.7, [6.4, 6.5, 8.5], True),
    ("PM2.5 concentration", 40.0, [6.5], True),
    ("PM2.5 concentration", 30.0, [6.5], False),    # 4.6x: within the factor
    ("PM2.5 concentration", 3.0, [0.4], False),     # 7.5x but only 2.6 µg/m³ apart
    ("PM2.5 concentration", 0.0, [40.0], False),    # low readings are never 5x below anything
    # Temperature: an absolute distance only.
    ("Air temperature", 25.0, [12.0], True),
    ("Air temperature", 21.0, [12.0], False),
    # Pressure: no rule. KNMI reports it at sea level, sensors at their own height, so a correct
    # sensor at 110 m (Heerlen) reads about 13 hPa below KNMI.
    ("Air pressure", 999.0, [1012.0], False),
    ("Relative humidity", 10.0, [90.0], False),     # no rule: never an outlier
])
def test_outlier_rule(parameter: str, value: float, reference: list[float], flagged: bool) -> None:
    assert (p.outlier_detail(parameter, value, reference, "official station reading(s)") is not None) is flagged


def test_outlier_detail_names_the_median_and_the_source() -> None:
    detail = p.outlier_detail("PM2.5 concentration", 226.7, [6.7, 8.5], "official station reading(s)")
    assert detail is not None
    assert "7.6" in detail and "2 official station reading(s)" in detail and "Jayaratne" in detail


@pytest.mark.parametrize(("name", "public"), [
    ("GEO_SensorCommunity 68085", "SensorCommunity 68085"),
    ("GEO_Luchtmeetnet Amsterdam-Oude Schans", "Luchtmeetnet Amsterdam-Oude Schans"),
    ("Luchtmeetnet Amsterdam", "Luchtmeetnet Amsterdam"),
    ("XGEO_thing", "XGEO_thing"),
])
def test_public_station_name(name: str, public: str) -> None:
    assert p.public_station_name(name) == public


@pytest.mark.parametrize(("name", "key"), [
    ("SensorCommunity 68085", ("sensor_community", "68085")),
    ("SamenMeten LTD_68085", ("sensor_community", "68085")),
    ("Ohnics de-4034", ("ohnics", "de-4034")),
    ("SamenMeten OHN_de-4034", ("ohnics", "de-4034")),
    # Other Samen Meten networks are their own sensors, not copies of ours.
    ("SamenMeten HLL_hl_device_441", None),
    ("SamenMeten LUC_123", None),
    ("Luchtmeetnet Amsterdam-Westerpark", None),
])
def test_twin_key(name: str, key: tuple[str, str] | None) -> None:
    assert p.twin_key(name) == key


def test_ohnics_and_its_copy_are_not_confused_with_a_neighbour() -> None:
    """Matched by id: de-4034 is never paired with OHN_de-4094 (a location match did, 2026-11-20)."""
    assert p.twin_key("Ohnics de-4034") != p.twin_key("SamenMeten OHN_de-4094")
