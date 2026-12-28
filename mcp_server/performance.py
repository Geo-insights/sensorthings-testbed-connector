"""One value per performance parameter, with the other sourced values beside it.

bgi_catalog.measure_performance holds several rows for the same (measure, parameter) pair:
a rain garden retains 20 mm in one Dutch source and 150 mm in a US manual. Returned as a flat
list, an agent had to guess which one to quote. The goal scores already settled this with a
fixed rule (measure_miner computation/performance_pick.py, measure_miner#37); this module
applies the same rule, so the value shown is the value scored:

1. rows without any number are dropped;
2. the highest confidence wins (CONFIDENCE_ORDER); a mined row from before the citation fix
   (see _MINED_CITATIONS_HOLD_FROM) counts as "low" at most;
3. among those, rows measured in the Netherlands win;
4. among those, the rows added to the catalogue last win (by day: one extraction run counts as
   one date);
5. if several rows are left, their median is the value.

The rows that lost stay visible as other_values, with their region and, when it is certain, source.

The catalogue also stores air, surface and indoor temperature under one key
(cooling_effect_deg_c). classify_cooling() separates them, so a roof surface that is 17 degrees
cooler than bitumen is never reported as air cooling. Keep both in step with measure_miner:
a change to the rule there belongs here too.

Pure functions, no I/O.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from statistics import median
from typing import Any, cast

from mcp_server import ranking
from mcp_server.catalog_schemas import DecidedBy, PerformanceParam, PerformanceValue

CONFIDENCE_ORDER: tuple[str, ...] = ("high", "medium", "literature_coefficient", "low", "estimated")
# Until this day the miner linked every value of a run to the run's first source
# (fixed by measure_miner a4abf3e, on main since 2026-12-11; on production each mined batch
# up to the last one, of 2026-11-13, has exactly one source). A grass-paver
# cooling of 3.9 degrees cites a page that holds no temperature. So the citation of an older
# mined row is not shown; the pick rule still reads its country, as the goal scores do.
# Its confidence was the extractor's own judgement of a sentence nobody can now find, so such a
# row counts, and is shown, as "low" at most (Iust's MCP test 2026-12-24: 40 dB of noise
# reduction and 15 degrees of indoor cooling showed as "high" without a source).
_MINED = "measure_miner_llm_extraction"
_MINED_CITATIONS_HOLD_FROM = "2026-12-11"
_NL_LABELS = frozenset({"NL", "NETHERLANDS", "THE NETHERLANDS", "NEDERLAND"})

AIR_COOLING_KEY = "cooling_effect_deg_c"
# An air-temperature reduction above this is not taken at face value (the top of the heat
# score's range; field studies of urban green report about 1 degree by day).
AIR_COOLING_PLAUSIBLE_MAX_DEG_C = 6.0
# Cooling rows that are not outdoor air temperature: their own key and name.
_OTHER_COOLING = {
    "surface": ("surface_temperature_reduction_deg_c", "Surface temperature reduction"),
    "indoor": ("indoor_temperature_reduction_deg_c", "Indoor temperature reduction"),
    "unverified": ("cooling_effect_deg_c_unverified",
                   "Cooling, unverified: too large for outdoor air, not used in any score"),
}


@dataclass(frozen=True)
class _Row:
    key: str
    display_name: str | None
    unit: str | None
    typical: float | None
    low: float | None
    high: float | None
    confidence: str | None
    region: str | None
    source: str | None
    dutch: bool
    day: str
    row_id: str

    @property
    def value(self) -> float | None:
        """The typical value, else the midpoint of the range, else the one bound given."""
        if self.typical is not None:
            return self.typical
        if self.low is not None and self.high is not None:
            return (self.low + self.high) / 2
        return self.low if self.low is not None else self.high


def _number(value: Any) -> float | None:
    """A finite number, else None: PostgREST sends a numeric NaN as a string float() accepts."""
    number = ranking.number(value)
    return number if number is not None and math.isfinite(number) else None


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def classify_cooling(value: float | None, target: str | None, excerpt: str | None) -> str:
    """'air', 'surface', 'indoor' or 'unverified': which temperature a cooling row describes.

    A stated target or the source sentence decides. A row that states neither counts as air
    unless its value is implausible for air."""
    aim, sentence = (target or "").lower(), (excerpt or "").lower()
    if "indoor" in aim or "indoor" in sentence:
        return "indoor"
    if "surface" in aim or "surface temperature" in sentence:
        return "surface"
    if value is not None and value > AIR_COOLING_PLAUSIBLE_MAX_DEG_C:
        return "unverified"
    return "air"


def uncited_confidence(confidence: str | None) -> str | None:
    """The confidence of a mined row whose source is not certain: "low" unless it was lower already."""
    if confidence in CONFIDENCE_ORDER and _rank(confidence) < _rank("low"):
        return "low"
    return confidence


def _row(raw: Mapping[str, Any]) -> _Row:
    unit = raw.get("parameter_units") or {}
    conditions = raw.get("conditions")
    conditions = conditions if isinstance(conditions, Mapping) else {}
    evidence = raw.get("measure_evidence")
    evidence = evidence if isinstance(evidence, Mapping) else {}
    region, country = _text(conditions.get("region")), _text(evidence.get("country"))
    day = str(raw.get("created_at") or "")[:10]
    cited = raw.get("methodology") != _MINED or day >= _MINED_CITATIONS_HOLD_FROM
    row = _Row(
        key=raw["parameter_key"], display_name=unit.get("display_name"), unit=unit.get("unit_symbol"),
        typical=_number(raw.get("value_typical")), low=_number(raw.get("value_min")),
        high=_number(raw.get("value_max")),
        confidence=raw.get("confidence") if cited else uncited_confidence(raw.get("confidence")),
        region=region or (country if cited else None), source=_text(evidence.get("title")) if cited else None,
        dutch=any(label is not None and label.upper() in _NL_LABELS for label in (region, country)),
        day=day, row_id=str(raw.get("id") or ""),
    )
    if row.key == AIR_COOLING_KEY:
        kind = classify_cooling(row.value, _text(conditions.get("target")), _text(conditions.get("_source_excerpt")))
        if kind in _OTHER_COOLING:
            key, name = _OTHER_COOLING[kind]
            row = replace(row, key=key, display_name=name)
    return row


def _rank(confidence: str | None) -> int:
    return CONFIDENCE_ORDER.index(confidence) if confidence in CONFIDENCE_ORDER else len(CONFIDENCE_ORDER)


def _pick(rows: list[_Row]) -> tuple[list[_Row], DecidedBy]:
    """The rows the value comes from, and the step that settled it."""
    if len(rows) == 1:
        return rows, "single_source"
    group, decided_by = rows, cast("DecidedBy", "median")
    best = min(_rank(r.confidence) for r in group)
    steps: list[tuple[DecidedBy, Any]] = [
        ("confidence", lambda r, _: _rank(r.confidence) == best),
        ("dutch_source", lambda r, g: r.dutch or not any(x.dutch for x in g)),
        ("latest", lambda r, g: r.day == max(x.day for x in g)),
    ]
    for step, keep in steps:
        narrowed = [r for r in group if keep(r, group)]
        if len(narrowed) < len(group):
            group, decided_by = narrowed, step
    return group, (decided_by if len(group) == 1 else "median")


def _order(row: _Row) -> tuple[float, str]:
    return (row.value if row.value is not None else 0.0, row.row_id)


def _unique(rows: list[_Row]) -> list[PerformanceValue]:
    """The rows as other_values; the same value from the same source is listed once."""
    values: list[PerformanceValue] = []
    for r in rows:
        value = PerformanceValue(value_typical=r.typical, value_min=r.low, value_max=r.high,
                                 confidence=r.confidence, region=r.region, source=r.source)
        if value not in values:
            values.append(value)
    return values


def range_text(param: PerformanceParam) -> str | None:
    """The range of a parameter without a typical value, in words: '127 to 152.4 mm', 'up to 11.1 °C'."""
    if param.value_typical is not None:
        return None
    low, high = param.value_min, param.value_max
    unit = f" {param.unit}" if param.unit else ""
    if low is not None and high is not None:
        return f"{low:g} to {high:g}{unit}"
    if high is not None:
        return f"up to {high:g}{unit}"
    return f"at least {low:g}{unit}" if low is not None else None


def performance_params(raw_rows: Iterable[Mapping[str, Any]]) -> list[PerformanceParam]:
    """One PerformanceParam per parameter, ordered by parameter_key, whatever order the rows have."""
    groups: dict[str, list[_Row]] = {}
    for raw in raw_rows:
        row = _row(raw)
        if row.value is not None:
            groups.setdefault(row.key, []).append(row)

    out: list[PerformanceParam] = []
    for key, rows in sorted(groups.items()):
        rows.sort(key=_order)
        chosen, decided_by = _pick(rows)
        first = chosen[0]
        typical, low, high = first.typical, first.low, first.high
        regions, sources = {r.region for r in chosen}, {r.source for r in chosen}
        source = first.source if len(sources) == 1 else None
        # Every row the value does not come from; when the value has several origins, all of them.
        others = rows if len(sources) > 1 or len(regions) > 1 else [r for r in rows if r not in chosen]
        if len({(r.typical, r.low, r.high) for r in chosen}) > 1:
            # Values the rule cannot separate: the middle of them and the range they span, with
            # each of them still listed. No source states that middle, so none is named.
            typical = float(median(r.value for r in chosen if r.value is not None))
            bounds = [b for r in chosen for b in (r.low, r.typical, r.high) if b is not None]
            low, high = min(bounds), max(bounds)
            others, source = rows, None
        out.append(PerformanceParam(
            parameter_key=key, value_typical=typical, value_min=low, value_max=high,
            # Literature coefficients carry no unit; another row of the same parameter may.
            display_name=next((r.display_name for r in (*chosen, *rows) if r.display_name), None),
            unit=next((r.unit for r in (*chosen, *rows) if r.unit), None), confidence=first.confidence,
            region=first.region if len(regions) == 1 else None,
            source=source,
            decided_by=decided_by,
            other_values=_unique(others),
        ))
    return out
