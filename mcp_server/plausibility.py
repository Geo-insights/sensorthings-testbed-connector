"""Plausibility of sensor readings before they reach a client.

The live client eval of 2026-12-10 got -142.51 °C, 656.8 hPa, PM2.5 226.7 µg/m³, a noise
level of 5 dB(A) and an eight-day-old "latest" PM2.5 reading near Amsterdam Centraal, all
without a word of warning (connector #61). This module decides, per reading:

- whether it is physically possible (``BOUNDS``). An impossible value is left out of the
  answer and counted in the result's ``withheld`` summary with its reason, so a client
  can say "N readings were left out because ..." instead of quoting a broken sensor;
- whether it is far from the official reference stations nearby (``OUTLIER_RULES``). An
  outlier stays in the answer with a flag: it may be a real local peak (a barbecue, a
  bus stop), so it is the client's call, but it must not be presented as typical;
- whether it is stale (older than ``STALE_AFTER_SECONDS``);
- which station it is: the internal ``GEO_`` prefix is removed from names, and a sensor
  that Samen Meten republishes (``LTD_<sensor.community id>``, ``OHN_<ohnics name>``) is
  recognised as the same physical sensor (``twin_key``).

Every bound and threshold below carries its source. A parameter without an entry is not
checked, and a reading of it is never withheld or flagged as an outlier. Do not tune a
number to make a test pass: change it only with a better source, and say which.
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass

# -- Physical bounds ---------------------------------------------------------------


@dataclass(frozen=True)
class Bounds:
    """The range a value can physically take, in the parameter's canonical unit.

    None on a side means that side is not bounded.
    """

    low: float | None
    high: float | None
    source: str


_AIR_TEMPERATURE = Bounds(
    -35.0, 45.0,
    "KNMI national records: -27.4 °C (Winterswijk, 27 January 1942) and 40.7 °C "
    "(Gilze-Rijen, 25 July 2019); a margin of a few degrees is added.",
)
_NON_NEGATIVE = "A concentration, amount or rate cannot be negative (by definition)."
# Most citizen PM sensors in the Netherlands (Sensor.Community, many Samen Meten kits) use
# the Nova Fitness SDS011, whose datasheet gives a range of 0.0-999.9 µg/m³.
_PM = Bounds(0.0, 1000.0, "Negative is impossible; above the 0-999.9 µg/m³ range of the SDS011 "
                          "particle sensor (Nova Fitness datasheet) that most citizen sensors use.")
# The DNMS noise sensor of Sensor.Community uses the ICS-43434 microphone: 65 dB(A) SNR, so
# a self-noise of about 29 dB(A). 140 dB(A) is the threshold of pain.
_NOISE = Bounds(20.0, 140.0, "Below the self-noise of the ICS-43434 microphone of the DNMS noise "
                             "sensor (about 29 dB(A), from its 65 dB SNR); above 140 dB(A), the "
                             "threshold of pain.")

# Keyed by the ObservedProperty name (the canonical display name in app/sta/canonical.py),
# which is what each reading carries as ``parameter``.
BOUNDS: dict[str, Bounds] = {
    "Air temperature": _AIR_TEMPERATURE,
    # Dew point and wet-bulb temperature never exceed the air temperature (by definition),
    # so the air temperature's bounds hold for them as well.
    "Dew point temperature": _AIR_TEMPERATURE,
    "Wet bulb temperature": _AIR_TEMPERATURE,
    "Relative humidity": Bounds(0.0, 100.0, "Relative humidity is 0-100 % by definition."),
    # Sea-level pressure in the Netherlands ranged from 954.2 hPa (Eelde, 27 November 1983,
    # KNMI) to about 1053 hPa (record of the early 20th century). Sensors report pressure
    # at their own height, about 1.2 hPa lower per 10 m: the low bound covers a sensor up
    # to about 200 m on the lowest day on record, the high bound leaves 17 hPa of margin.
    "Air pressure": Bounds(930.0, 1070.0,
                           "Dutch sea-level records are 954.2 hPa (Eelde, 1983, KNMI) and about "
                           "1053 hPa; the band allows for sensors up to about 200 m above sea level."),
    "PM2.5 concentration": _PM,
    "PM10 concentration": _PM,
    "Noise level (LAeq)": _NOISE,
    "Noise level minimum (LAmin)": _NOISE,
    "Noise level maximum (LAmax)": _NOISE,
    "Wind direction": Bounds(0.0, 360.0, "A direction is 0-360 degrees by definition."),
    "Soil moisture content": Bounds(0.0, 1.0, "A volume fraction (m³/m³) is 0-1 by definition."),
    **{name: Bounds(0.0, None, _NON_NEGATIVE) for name in (
        "Wind speed", "Wind gust speed", "Precipitation", "Rainfall rate", "Evapotranspiration",
        "Solar radiation", "UV index", "Visibility", "CO2 concentration", "Nitrogen dioxide",
        "Ozone", "Sulfur dioxide", "Carbon monoxide", "Ammonia", "Benzene",
    )},
}


def out_of_bounds(parameter: str, value: object) -> Bounds | None:
    """The bounds a numeric value breaks, or None (in bounds, not numeric, or unchecked)."""
    bounds = BOUNDS.get(parameter)
    if bounds is None or not isinstance(value, int | float) or isinstance(value, bool):
        return None
    if bounds.low is not None and value < bounds.low:
        return bounds
    if bounds.high is not None and value > bounds.high:
        return bounds
    return None


def bounds_text(bounds: Bounds) -> str:
    low = "-inf" if bounds.low is None else f"{bounds.low:g}"
    high = "+inf" if bounds.high is None else f"{bounds.high:g}"
    return f"{low} to {high}"


# -- Outliers against official stations -----------------------------------------------

# The official networks: Luchtmeetnet (RIVM and the regional agencies, reference methods
# under EU Directive 2008/50/EC) and KNMI's WMO-standard weather stations. Their readings
# are what a low-cost sensor is compared with; they are never flagged against themselves.
REFERENCE_SOURCES = frozenset({"luchtmeetnet", "knmi_weather"})

# Without a reference station of the parameter within the radius, a reading is compared
# with the median of all readings of the parameter nearby, if there are at least this many
# (with fewer, a median says nothing about which one is wrong).
MIN_PEERS = 3


@dataclass(frozen=True)
class OutlierRule:
    """When a reading is far enough from the nearby reference median to flag.

    Flagged when it differs from the median by more than ``max_abs_diff`` and, if
    ``max_ratio`` is set, also by more than ``(max_ratio - 1)`` times the median (so a
    factor of ``max_ratio`` above it). The absolute floor keeps small values, where a
    ratio means little (2 against 0.4 µg/m³), from being flagged.
    """

    max_abs_diff: float
    max_ratio: float | None
    source: str


_PM_RULE = OutlierRule(
    10.0, 5.0,
    "Low-cost optical PM sensors over-read in humid air (Jayaratne et al. 2018, Atmos. Meas. "
    "Tech. 11, 4883-4890), so some distance from the reference is normal. A factor of 5 and "
    "10 µg/m³ above the official stations nearby is our threshold beyond that known bias, "
    "not a standard.",
)

OUTLIER_RULES: dict[str, OutlierRule] = {
    "PM2.5 concentration": _PM_RULE,
    "PM10 concentration": _PM_RULE,
    "Air temperature": OutlierRule(
        10.0, None,
        "The urban heat island of a Dutch city reaches about 8 °C at night (Heusinkveld et al. "
        "2014, J. Geophys. Res. Atmos. 119, 677-692, Rotterdam); more than 10 °C from the "
        "official stations nearby is beyond that.",
    ),
    "Air pressure": OutlierRule(
        10.0, None,
        "Pressure drops about 1.2 hPa per 10 m of height and changes only a few hPa per 100 km "
        "horizontally; 10 hPa from the official stations nearby means a height difference of "
        "about 80 m, which the Dutch landscape rarely has.",
    ),
}


def outlier_detail(parameter: str, value: object, reference: list[float], against: str) -> str | None:
    """Why the value is an outlier against ``reference`` values, or None.

    ``against`` names what the reference is ("official stations", "sensors nearby").
    """
    rule = OUTLIER_RULES.get(parameter)
    if rule is None or not reference or not isinstance(value, int | float) or isinstance(value, bool):
        return None
    median = statistics.median(reference)
    diff = abs(value - median)
    if diff <= rule.max_abs_diff:
        return None
    if rule.max_ratio is not None and diff <= (rule.max_ratio - 1) * abs(median):
        return None
    return (f"{value:g} is far from the median of {median:g} of {len(reference)} {against} "
            f"within the radius ({rule.source})")


# -- Staleness ----------------------------------------------------------------------

# get_data_freshness calls a source offline after 24 hours without an observation; a
# "latest" reading older than that is not a current value.
STALE_AFTER_SECONDS = 86_400


# -- Station identity ---------------------------------------------------------------

# Things on our FROST carry an internal "GEO_" prefix (seen on production 2026-12-10:
# "GEO_SensorCommunity 68085"). It means nothing to a client.
_INTERNAL_PREFIX = "GEO_"


def public_station_name(name: str) -> str:
    return name[len(_INTERNAL_PREFIX):] if name.startswith(_INTERNAL_PREFIX) else name


# Samen Meten (RIVM) republishes other networks' sensors under its own name: Sensor.Community
# sensor N as "LTD_N" and Ohnics device X as "OHN_X" (Thing properties.original_name). They
# are matched by id, never by location: Samen Meten rounds coordinates to 3 decimals, and a
# location match pairs the wrong devices (checked on production 2026-11-20).
_TWIN_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^SensorCommunity (\d+)$"), "sensor_community"),
    (re.compile(r"^SamenMeten LTD_(\d+)$"), "sensor_community"),
    (re.compile(r"^Ohnics (\S+)$"), "ohnics"),
    (re.compile(r"^SamenMeten OHN_(\S+)$"), "ohnics"),
)


def twin_key(station_name: str) -> tuple[str, str] | None:
    """(network, sensor id) of a physical sensor that may appear under two sources, or None.

    ``station_name`` is the public name (without ``GEO_``).
    """
    for pattern, network in _TWIN_PATTERNS:
        m = pattern.match(station_name)
        if m:
            return network, m.group(1)
    return None
