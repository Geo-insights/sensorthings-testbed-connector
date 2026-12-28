"""MCP tool implementations for Geo-Insights environmental data.

Each tool queries the FROST SensorThings API and returns structured results
with source attribution for CC-BY compliance.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import math
from collections.abc import Iterable, Sequence
from typing import Any, TypeGuard

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from app.sta.canonical import CanonicalDatastream, DatastreamMeta, resolve
from mcp_server.config import settings
from mcp_server.errors import invalid_coordinates, invalid_parameter
from mcp_server.frost_client import CircuitOpen, FrostReadClient
from mcp_server.plausibility import (
    MIN_PEERS,
    REFERENCE_SOURCES,
    STALE_AFTER_SECONDS,
    Bounds,
    below_zero_detail,
    bounds_text,
    out_of_bounds,
    outlier_detail,
    public_station_name,
    twin_key,
)
from mcp_server.schemas import (
    EmptyReason,
    FreshnessEntry,
    FreshnessResult,
    HistoryReading,
    HistoryResult,
    ParameterInfo,
    ParametersResult,
    Reading,
    ReadingFlag,
    ReadingsResult,
    SourceInfo,
    SourcesResult,
    SourceState,
    StationHistory,
    TwinReading,
    TwinStation,
    WithheldExample,
    WithheldGroup,
)
from mcp_server.sources import BY_KEY, SOURCES, SourceMeta
from mcp_server.sources import attribution as source_attribution
from mcp_server.validation import check_coverage

logger = logging.getLogger(__name__)

# UCUM code (or the canonical symbol) -> the unit as people write it. The connector pushes
# canonical units to FROST, but a datastream may carry the UCUM code ("Cel"); a model shown
# only that writes "31 Cel". Built from app/sta/canonical.py, with superscripts for the
# few symbols canonical keeps in plain ASCII.
_PRETTY_UNITS = {"ug/m3": "µg/m³", "mg/m3": "mg/m³", "m3/m3": "m³/m³",
                 "W/m2": "W/m²", "deg": "°"}
_DISPLAY_UNITS: dict[str, str] = {}
for _member in CanonicalDatastream:
    _shown = _PRETTY_UNITS.get(_member.meta.unit, _member.meta.unit)
    _DISPLAY_UNITS[_member.meta.ucum or _member.meta.unit] = _shown
    _DISPLAY_UNITS[_member.meta.unit] = _shown


def display_unit(symbol: str) -> str:
    """The unit as people write it; an unknown symbol is returned as it is."""
    return _DISPLAY_UNITS.get(symbol, symbol)


def _get_attribution(source_name: str) -> str:
    """Licence attribution for a source (CC-BY compliance: included in every reading)."""
    return source_attribution(source_name)


# -- Spatial query helpers ----------------------------------------------------
#
# FROST's geo.distance() takes two arguments and compares in the units of the
# stored geometry: WGS84 degrees, not metres (checked on production 2026-12-04:
# "lt 0.05" matched 218 datastreams around Rotterdam, "lt 5000" all of them). It
# cannot $orderby a distance either (HTTP 500). So the filter uses a radius in
# degrees wide enough to contain the requested circle, and the exact distance,
# the cut-off and the nearest-first order are done here with haversine.

MAX_RADIUS_KM = 50.0
FROST_MAX_TOP = 1000  # one query; more matches set ``truncated``
# get_readings_history returns the nearest stations only: 5 unless asked, at most 25. It used
# to return up to 100, and 3 days within 5 km came to 175,000 characters (Iust, 2026-12-09).
DEFAULT_HISTORY_STATIONS = 5
MAX_HISTORY_STATIONS = 25
_KM_PER_DEGREE = 111.32
_EARTH_RADIUS_KM = 6371.0088


def _check_radius(radius_km: float) -> None:
    if not (0 < radius_km <= MAX_RADIUS_KM):
        raise ToolError(json.dumps({
            "error": "invalid_radius",
            "retryable": False,
            "message": f"radius_km={radius_km} is outside the allowed range",
            "fix": f"Use a radius greater than 0 and at most {MAX_RADIUS_KM:g} km",
        }))


def _check_limit(limit: int, maximum: int) -> int:
    """Reject a limit below 1; cap one above the documented maximum."""
    if limit < 1:
        raise ToolError(json.dumps({
            "error": "invalid_limit",
            "retryable": False,
            "message": f"limit={limit} must be at least 1",
            "fix": f"Use a limit between 1 and {maximum}",
        }))
    return min(limit, maximum)


def _near_filter(lat: float, lon: float, radius_km: float) -> str:
    """A FROST filter that contains every point within radius_km of (lat, lon).

    One degree of longitude is the shortest degree at this latitude, so a circle of
    radius_km / km-per-longitude-degree degrees covers the whole circle in km (and
    a little more north-south, which the haversine cut-off removes).
    """
    cos_lat = max(math.cos(math.radians(lat)), 0.01)
    radius_deg = radius_km / (_KM_PER_DEGREE * cos_lat)
    return (
        f"geo.distance(Thing/Locations/location, geography'POINT({lon:.6f} {lat:.6f})') "
        f"lt {radius_deg:.6f}"
    )


def _odata_string(value: str) -> str:
    """An OData string literal: single quotes doubled."""
    return "'" + value.replace("'", "''") + "'"


def _parameter_filter(canonical: CanonicalDatastream) -> str:
    """Datastreams of one canonical parameter.

    Datastream names carry the display name ("... - PM2.5 concentration"), never the
    canonical key, and ``properties/streamKey`` holds aliases ("temperature" and
    "air_temperature" both exist). The ObservedProperty name is the canonical display
    name for every source, aliases included.
    """
    return f"ObservedProperty/name eq {_odata_string(canonical.meta.display_name)}"


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * _EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def _thing_point(thing: dict[str, Any]) -> tuple[float | None, float | None]:
    """(lat, lon) of a Thing's first Point location, or (None, None)."""
    for loc in thing.get("Locations") or []:
        geom = loc.get("location") or {}
        coords = geom.get("coordinates")
        if geom.get("type", "Point") == "Point" and isinstance(coords, list) and len(coords) >= 2:
            try:
                return float(coords[1]), float(coords[0])
            except (TypeError, ValueError):
                continue
    return None, None


def _distance(lat: float, lon: float, thing: dict[str, Any]) -> tuple[float | None, float | None, float | None]:
    """(station lat, station lon, km from the requested point)."""
    s_lat, s_lon = _thing_point(thing)
    if s_lat is None or s_lon is None:
        return None, None, None
    return s_lat, s_lon, round(_haversine_km(lat, lon, s_lat, s_lon), 3)


def _within(dist_km: float | None, radius_km: float) -> bool:
    # A Thing whose location is not a Point matched FROST's spatial filter, so it is
    # near; keep it, sorted after the measured ones.
    return dist_km is None or dist_km <= radius_km


def _nearest_first(dist_km: float | None) -> float:
    return dist_km if dist_km is not None else float("inf")


_THING_EXPAND = "Thing($select=name,properties;$expand=Locations($select=location))"


async def _per_source(client: FrostReadClient, fn: Any,
                      sources: Sequence[SourceMeta] = SOURCES) -> list[tuple[SourceMeta, Any]]:
    """Run ``fn(meta)`` for every source (or the ones given) in parallel, each within the per-source budget.

    Returns (source, result or exception) pairs, in source order. ``fn`` queries with
    ``source=meta.key``, so failures count against that source's breaker. Running out of
    time counts too (the cancelled request never reports back itself): a source that
    keeps timing out is soon skipped at once instead of costing the full budget each call.
    """
    async def bounded(meta: SourceMeta) -> Any:
        try:
            return await asyncio.wait_for(fn(meta), timeout=settings.source_timeout_seconds)
        except TimeoutError:
            client.source_breaker(meta.key).record_failure()
            raise

    results = await asyncio.gather(*(bounded(m) for m in sources), return_exceptions=True)
    return list(zip(sources, results, strict=True))


def _raise_if_all_failed(pairs: list[tuple[SourceMeta, Any]]) -> None:
    """Every source failed: the data source as a whole is down, so fail the call."""
    errors = [r for _, r in pairs if isinstance(r, BaseException)]
    if pairs and len(errors) == len(pairs):
        circuit = next((e for e in errors if isinstance(e, CircuitOpen)), None)
        raise circuit or errors[0]


# A source with no Things in FROST: registered in sources.py, but nothing was ever registered for it
# (connector source switched off, or it never found a station). Which of these is not visible here.
NO_STATIONS_NOTE = ("No stations: this source is registered in Geo-Insights but has no stations in its "
                    "database, so there are no readings from it anywhere. Why is not known here (e.g. its "
                    "connector is not switched on).")


async def list_sources(client: FrostReadClient) -> SourcesResult:
    """Every known source with its station and datastream counts.

    Counted per source with ``$count`` (two light queries each, in parallel). The old
    version grouped the first 1000 Things, so any source past them was missing.
    """
    async def counts(meta: SourceMeta) -> tuple[int, int]:
        flt = f"properties/source eq {_odata_string(meta.key)}"
        things = await client.get_things(top=0, filter_=flt, count=True, source=meta.key)
        datastreams = await client.get_datastreams(top=0, filter_=f"Thing/{flt}", count=True, source=meta.key)
        return int(things.get("@iot.count", 0)), int(datastreams.get("@iot.count", 0))

    pairs = await _per_source(client, counts)
    _raise_if_all_failed(pairs)
    sources: list[SourceInfo] = []
    for meta, result in pairs:
        if isinstance(result, BaseException):
            logger.warning("list_sources: %s failed: %s", meta.key, type(result).__name__)
            sources.append(SourceInfo(name=meta.key, display_name=meta.display_name, station_count=None,
                                      datastream_count=None, source_attribution=meta.attribution,
                                      available=False, error=_error_name(result)))
        else:
            empty = result[0] == 0
            sources.append(SourceInfo(name=meta.key, display_name=meta.display_name, station_count=result[0],
                                      datastream_count=result[1], source_attribution=meta.attribution,
                                      empty=empty, note=NO_STATIONS_NOTE if empty else None))
    return SourcesResult(sources=sources)


def _error_name(exc: BaseException) -> str:
    return "timeout" if isinstance(exc, (TimeoutError, httpx.TimeoutException)) else type(exc).__name__


async def get_parameters() -> ParametersResult:
    """List all available environmental parameters with units and aliases.

    Returns every canonical parameter name. Each is a valid value for the
    ``parameter`` argument in ``get_latest_readings``.
    This is a pure in-memory lookup — no FROST query needed.
    """
    from app.sta.canonical import _ALIASES

    # Build reverse alias map: canonical name -> list of aliases
    alias_map: dict[str, list[str]] = {}
    for alias, canonical in _ALIASES.items():
        alias_map.setdefault(canonical.value, []).append(alias)

    params: list[ParameterInfo] = []
    for member in CanonicalDatastream:
        meta: DatastreamMeta = member.meta
        ucum_code = meta.ucum if meta.ucum else meta.unit
        params.append(ParameterInfo(
            name=member.value,
            display_name=meta.display_name,
            unit_display=meta.unit,
            unit_ucum=ucum_code,
            definition_url=meta.definition,
            aliases=sorted(
                set(alias_map.get(member.value, [])) | {member.value}
            ),
        ))

    return ParametersResult(parameters=params)


async def get_latest_readings(
    client: FrostReadClient,
    lat: float,
    lon: float,
    radius_km: float = 10.0,
    parameter: str | None = None,
    limit: int = 100,
) -> ReadingsResult:
    """Get latest environmental readings near a location.

    Physically impossible readings are left out and counted in ``withheld``; stale and
    outlying readings are kept with a flag; a sensor that two sources publish is counted
    once (see ``mcp_server.plausibility``). An empty answer says why in ``empty_reason``.
    """
    # Validate coordinates
    if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        raise ToolError(json.dumps(invalid_coordinates(lat, lon)))
    check_coverage(lat, lon)

    # Validate parameter if provided
    canonical = None
    if parameter:
        canonical = resolve(parameter)
        if canonical is None:
            valid = sorted(m.value for m in CanonicalDatastream)
            raise ToolError(json.dumps(invalid_parameter(parameter, valid)))

    _check_radius(radius_km)
    limit = _check_limit(limit, 500)

    filter_parts = [_near_filter(lat, lon, radius_km)]
    if canonical:
        filter_parts.append(_parameter_filter(canonical))

    # One query for every datastream in the area with its latest observation
    # (around 1 s for the ~950 datastreams within 10 km of central Rotterdam); the
    # nearest `limit` are picked here, since FROST cannot order by distance.
    try:
        data = await client.get_datastreams(
            top=FROST_MAX_TOP,
            filter_=" and ".join(filter_parts),
            expand=(
                f"{_THING_EXPAND},"
                "ObservedProperty($select=name),"
                "Observations($select=phenomenonTime,result;$top=1;$orderby=phenomenonTime desc)"
            ),
        )
    except CircuitOpen:
        raise
    except (httpx.HTTPError, Exception) as exc:
        logger.error("FROST query failed for get_latest_readings: %s", exc)
        raise

    rows = data.get("value", [])
    now = datetime.datetime.now(datetime.UTC)
    withheld = _Withheld()
    in_radius: list[dict[str, Any]] = []
    readings: list[Reading] = []
    for ds in rows:
        thing = ds.get("Thing") or {}
        s_lat, s_lon, dist_km = _distance(lat, lon, thing)
        if not _within(dist_km, radius_km):
            continue
        in_radius.append(ds)
        observations = ds.get("Observations") or []
        if not observations:
            continue

        obs = observations[0]
        source = (thing.get("properties") or {}).get("source", "unknown")
        name = public_station_name(thing.get("name", ""))
        param_name = (ds.get("ObservedProperty") or {}).get("name", ds.get("name", ""))
        unit = (ds.get("unitOfMeasurement") or {}).get("symbol", "")
        value = obs.get("result")
        timestamp = obs.get("phenomenonTime")
        broken = out_of_bounds(param_name, value, source)
        if broken is not None:
            withheld.add(param_name, broken, display_unit(unit),
                         WithheldExample(station_name=name, source=source, value=value, timestamp=timestamp))
            continue
        near_zero = below_zero_detail(param_name, value, source)
        readings.append(Reading(
            parameter=param_name,
            value=value,
            unit=unit,
            unit_display=display_unit(unit),
            timestamp=timestamp,
            age_seconds=_age_seconds(timestamp, now),
            station_name=name,
            lat=s_lat,
            lon=s_lon,
            source=source,
            source_attribution=_get_attribution(source),
            distance_km=dist_km,
            flags=[ReadingFlag(code="below_zero", detail=near_zero)] if near_zero else [],
        ))

    # Twins and outliers are judged on everything in the radius, before the nearest
    # `limit` are kept: a reference station just past the cut still counts.
    readings, merged = _merge_twins(readings)
    _flag_stale(readings)
    _flag_outliers(readings)

    readings.sort(key=lambda r: _nearest_first(r.distance_km))
    readings = readings[:limit]
    empty_reason = None
    if not readings:
        empty_reason = await _empty_reason(client, canonical, in_radius, radius_km, withheld)
    return ReadingsResult(
        readings=readings,
        count=len(readings),
        center_lat=lat,
        center_lon=lon,
        radius_km=radius_km,
        truncated=len(rows) >= FROST_MAX_TOP,
        withheld=withheld.groups(),
        twins_merged=merged,
        empty_reason=empty_reason,
    )


# -- Reading quality (connector #61) --------------------------------------------------


class _Withheld:
    """Readings outside the physically possible range, per parameter: counted with examples, never
    silently dropped."""

    MAX_EXAMPLES = 5

    def __init__(self) -> None:
        self._groups: dict[str, WithheldGroup] = {}

    def add(self, parameter: str, bounds: Bounds, unit_display: str, example: WithheldExample) -> None:
        group = self._groups.get(parameter)
        if group is None:
            group = self._groups[parameter] = WithheldGroup(
                parameter=parameter, count=0, bounds=bounds_text(bounds), unit_display=unit_display,
                bounds_source=bounds.source)
        group.count += 1
        if len(group.examples) < self.MAX_EXAMPLES:
            group.examples.append(example)

    @property
    def count(self) -> int:
        return sum(g.count for g in self._groups.values())

    def groups(self) -> list[WithheldGroup]:
        return [self._groups[k] for k in sorted(self._groups)]


def _parse_time_or_none(value: object) -> datetime.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return _parse_phenomenon_time(value)
    except ValueError:
        return None


def _age_seconds(timestamp: object, now: datetime.datetime) -> int | None:
    when = _parse_time_or_none(timestamp)
    return None if when is None else max(0, int((now - when).total_seconds()))


def _is_number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _merge_twins(readings: list[Reading]) -> tuple[list[Reading], int]:
    """Count a sensor that two sources publish once: keep the newest reading, note the other.

    Samen Meten republishes Sensor.Community and Ohnics sensors, hours later and as hourly
    values, so both copies showed up near Amsterdam Centraal with different values. The
    newest is kept (on a tie the original network's); the other copy is attached to it
    in ``also_published_as``, value and time included, so nothing is lost.
    """
    groups: dict[tuple[str, str, str], list[Reading]] = {}
    for r in readings:
        key = twin_key(r.station_name)
        if key is not None:
            groups.setdefault((*key, r.parameter), []).append(r)

    dropped: set[int] = set()
    for group in groups.values():
        if len({r.source for r in group}) < 2:
            continue  # one source: e.g. two instruments of one Sensor.Community station
        oldest = datetime.datetime.min.replace(tzinfo=datetime.UTC)
        keep = max(group, key=lambda r: (_parse_time_or_none(r.timestamp) or oldest, r.source != "samen_meten"))
        for other in group:
            if other is keep or other.source == keep.source:
                continue
            keep.also_published_as.append(TwinReading(source=other.source, station_name=other.station_name,
                                                      value=other.value, timestamp=other.timestamp))
            dropped.add(id(other))
    return [r for r in readings if id(r) not in dropped], len(dropped)


def _duration_words(seconds: int) -> str:
    return f"{seconds / 86_400:.0f} days" if seconds >= 2 * 86_400 else f"{seconds / 3600:.0f} hours"


def _flag_stale(readings: Iterable[Reading]) -> None:
    """Flag a reading older than its source's offline limit (24 hours unless sources.py says otherwise)."""
    for r in readings:
        meta = BY_KEY.get(r.source)
        limit = meta.offline_after_s if meta else STALE_AFTER_SECONDS
        if r.age_seconds is not None and r.age_seconds > limit:
            r.flags.append(ReadingFlag(
                code="stale",
                detail=f"{_duration_words(r.age_seconds)} old: not a current value (for this source a reading "
                       f"older than {_duration_words(limit)} counts as stale, as in get_data_freshness)"))


def _is_stale(r: Reading) -> bool:
    return any(f.code == "stale" for f in r.flags)


def _flag_outliers(readings: list[Reading]) -> None:
    """Flag low-cost readings far from the official stations nearby (or, without one, the other sensors)."""
    by_param: dict[str, list[Reading]] = {}
    for r in readings:
        if _is_number(r.value) and not _is_stale(r):
            by_param.setdefault(r.parameter, []).append(r)
    for param, group in by_param.items():
        refs = [float(r.value) for r in group if r.source in REFERENCE_SOURCES]  # type: ignore[arg-type]
        if refs:
            reference, against = refs, "official station reading(s)"
        elif len(group) >= MIN_PEERS:
            reference, against = [float(r.value) for r in group], "sensor readings"  # type: ignore[arg-type]
        else:
            continue
        for r in group:
            if r.source in REFERENCE_SOURCES:
                continue
            detail = outlier_detail(param, r.value, reference, against)
            if detail:
                r.flags.append(ReadingFlag(code="outlier", detail=detail))


async def _empty_reason(client: FrostReadClient, canonical: CanonicalDatastream | None,
                        in_radius: list[dict[str, Any]], radius_km: float, withheld: _Withheld) -> EmptyReason:
    """Why a readings search found nothing (connector #62), naming the sources."""
    if withheld.count:
        return EmptyReason(
            code="all_withheld",
            message=f"All {withheld.count} reading(s) within {radius_km:g} km were outside the physically "
                    "possible range and were left out; see withheld.")
    if in_radius:
        keys = sorted({str(((ds.get("Thing") or {}).get("properties") or {}).get("source", "unknown"))
                       for ds in in_radius})
        states = await _source_states(client, [BY_KEY[k] for k in keys if k in BY_KEY])
        return EmptyReason(
            code="stations_without_observations",
            message=f"{len(in_radius)} datastream(s) within {radius_km:g} km have no observations at all "
                    f"(source: {', '.join(keys)}).",
            sources=states)
    if canonical is None:
        return EmptyReason(
            code="no_station_in_radius",
            message=f"No station of any source lies within {radius_km:g} km of this point. "
                    f"Widen the radius (at most {MAX_RADIUS_KM:g} km).")

    what = canonical.meta.display_name

    async def measures(meta: SourceMeta) -> int:
        flt = f"{_parameter_filter(canonical)} and Thing/properties/source eq {_odata_string(meta.key)}"
        res = await client.get_datastreams(top=0, filter_=flt, count=True, source=meta.key)
        return int(res.get("@iot.count", 0))

    pairs = await _per_source(client, measures)
    measuring = [meta for meta, n in pairs if not isinstance(n, BaseException) and n > 0]
    unknown = [meta for meta, n in pairs if isinstance(n, BaseException)]
    if not measuring and not unknown:
        return EmptyReason(
            code="no_source_measures_parameter",
            message=f"No source in Geo-Insights measures {what} anywhere in the Netherlands.")

    states = await _source_states(client, measuring)
    message = f"No station that measures {what} lies within {radius_km:g} km of this point."
    if states:
        described = "; ".join(f"{st.display_name} ({_state_words(st)})" for st in states)
        message += f" Sources that measure {what}: {described}."
        if all(st.status == "offline" for st in states) and not unknown:
            message += (" All of them are offline (nothing within their normal delay), so a wider radius "
                        "will not find a current value either.")
        elif radius_km < MAX_RADIUS_KM:
            message += f" A wider radius (up to {MAX_RADIUS_KM:g} km) may find one."
    if unknown:
        # A failed count says nothing about whether the source measures this parameter.
        message += (" Whether these sources measure it could not be checked just now: "
                    f"{', '.join(m.display_name for m in unknown)}.")
        states += [SourceState(source=m.key, display_name=m.display_name, status="unknown") for m in unknown]
    return EmptyReason(code="no_station_in_radius", message=message, sources=states)


def _state_words(state: SourceState) -> str:
    if state.status == "offline":
        if state.latest_observation:
            return f"offline, latest observation {state.latest_observation}"
        return "offline: no observations"
    if state.status == "unknown":
        return "its state could not be checked just now"
    return f"{state.status}, latest observation {state.latest_observation}"


async def _source_states(client: FrostReadClient, metas: Sequence[SourceMeta]) -> list[SourceState]:
    """The freshness of the given sources, as get_data_freshness reports it."""
    if not metas:
        return []
    now = datetime.datetime.now(datetime.UTC)
    pairs = await _per_source(client, lambda meta: _latest_time(client, meta, now), metas)
    states = []
    for meta, when in pairs:
        if isinstance(when, BaseException):
            status, latest = "unknown", None
        elif when is None:
            status, latest = "offline", None
        else:
            status, latest = _status(_age(when, now), meta), when
        states.append(SourceState(source=meta.key, display_name=meta.display_name, status=status,
                                  latest_observation=latest))
    return states


# -- get_readings_history (connector #63) ------------------------------------------------

AGGREGATIONS = ("hourly", "raw")

# Hourly means are computed here from raw observations (FROST v1.1 cannot aggregate), so
# the raw fetch is capped: at most this many observations in all and per station, newest
# first. 5,000 is about 17 days of a 5-minute sensor and all 30 days of an hourly one.
HOURLY_RAW_BUDGET = 30_000
MAX_RAW_PER_STATION = 5_000

# Claude Code caps a tool result at 25,000 tokens by default (MAX_MCP_OUTPUT_TOKENS); at
# roughly 4 bytes per token that is about 100 kB, and the MCP SDK sends the result as
# indented JSON text next to the structured copy. The budget applies to that text, with a
# 10% margin.
HISTORY_MAX_BYTES = 90_000


async def get_readings_history(
    client: FrostReadClient,
    lat: float,
    lon: float,
    parameter: str,
    start: str,
    end: str | None = None,
    radius_km: float = 10.0,
    limit: int = 100,
    aggregate: str = "raw",
    max_stations: int = DEFAULT_HISTORY_STATIONS,
) -> HistoryResult:
    """Get historical environmental readings near a location over a time range.

    ``aggregate`` defaults to raw here for direct callers; the MCP tool (apps.py) defaults
    to hourly, which is what clients get unless they ask for raw.
    """

    # Validate coordinates
    if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        raise ToolError(json.dumps(invalid_coordinates(lat, lon)))
    check_coverage(lat, lon)

    # Validate parameter (required, must resolve)
    canonical = resolve(parameter)
    if canonical is None:
        valid = sorted(m.value for m in CanonicalDatastream)
        raise ToolError(json.dumps(invalid_parameter(parameter, valid)))

    if aggregate not in AGGREGATIONS:
        raise ToolError(json.dumps({
            "error": "invalid_aggregate",
            "retryable": False,
            "message": f"aggregate={aggregate!r} is not one of {', '.join(AGGREGATIONS)}",
            "fix": "Use aggregate='hourly' (hourly means, the default) or 'raw' (every observation)",
        }))
    if not (1 <= max_stations <= MAX_HISTORY_STATIONS):
        raise ToolError(json.dumps({
            "error": "invalid_max_stations",
            "retryable": False,
            "message": f"max_stations={max_stations} is outside the allowed range",
            "fix": f"Use max_stations between 1 and {MAX_HISTORY_STATIONS}",
        }))

    # Parse start time
    try:
        start_dt = datetime.datetime.fromisoformat(start)
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=datetime.UTC)
    except (ValueError, TypeError):
        raise ToolError(json.dumps({
            "error": "invalid_start_time",
            "retryable": False,
            "message": f"Cannot parse start time '{start}' as ISO 8601",
            "fix": "Use ISO 8601 format, e.g. '2026-11-01T00:00:00Z'",
        })) from None

    # Parse end time (default: now)
    now = datetime.datetime.now(datetime.UTC)
    if end is not None:
        try:
            end_dt = datetime.datetime.fromisoformat(end)
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=datetime.UTC)
        except (ValueError, TypeError):
            raise ToolError(json.dumps({
                "error": "invalid_end_time",
                "retryable": False,
                "message": f"Cannot parse end time '{end}' as ISO 8601",
                "fix": "Use ISO 8601 format, e.g. '2026-11-14T00:00:00Z'",
            })) from None
    else:
        end_dt = now

    if end_dt <= start_dt:
        raise ToolError(json.dumps({
            "error": "invalid_time_range",
            "retryable": False,
            "message": f"end ({end_dt.isoformat()}) is not after start ({start_dt.isoformat()})",
            "fix": "Give an end time later than the start time, or leave end out for 'now'",
        }))

    # Max time window: 30 days
    if (end_dt - start_dt).total_seconds() > 30 * 86400:
        raise ToolError(json.dumps({
            "error": "time_window_too_large",
            "retryable": False,
            "message": "Time window exceeds maximum of 30 days",
            "fix": "Reduce the time range to 30 days or less",
        }))

    _check_radius(radius_km)
    limit = _check_limit(limit, 1000)

    # Format times for OData
    start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    end_iso = end_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    hourly = aggregate == "hourly"
    notes: list[str] = []

    # Step 1: every datastream of this parameter in the area, without observations
    # (cheap), so the nearest stations can be chosen here.
    try:
        candidates = await client.get_datastreams(
            top=FROST_MAX_TOP,
            filter_=f"{_near_filter(lat, lon, radius_km)} and {_parameter_filter(canonical)}",
            expand=_THING_EXPAND,
        )
    except CircuitOpen:
        raise
    except (httpx.HTTPError, Exception) as exc:
        logger.error("FROST query failed for get_readings_history (stations): %s", exc)
        raise

    rows = candidates.get("value", [])
    near: list[tuple[float | None, dict[str, Any]]] = []
    for ds in rows:
        _, _, dist_km = _distance(lat, lon, ds.get("Thing") or {})
        if ds.get("@iot.id") is not None and _within(dist_km, radius_km):
            near.append((dist_km, ds))
    near.sort(key=lambda pair: _nearest_first(pair[0]))
    # One entry per physical sensor: a Samen Meten copy of a Sensor.Community or Ohnics
    # sensor joins the original's entry instead of taking a station slot of its own, so
    # max_stations counts sensors, not copies.
    sensors = _group_twins([ds for _, ds in near])
    if len(rows) >= FROST_MAX_TOP or len(sensors) > max_stations:
        notes.append(f"Only the nearest {min(len(sensors), max_stations)} station(s) are returned"
                     + (f" of {len(sensors)} in the radius" if len(rows) < FROST_MAX_TOP else "")
                     + f"; max_stations (at most {MAX_HISTORY_STATIONS}) sets how many.")
    sensors = sensors[:max_stations]
    chosen = [ds for copies in sensors for ds in copies]

    if not chosen:
        return HistoryResult(stations=[], parameter=canonical.value, period_start=start_iso,
                             period_end=end_iso, total_readings=0, aggregation="hourly" if hourly else "raw",
                             truncated=bool(notes), truncation_note=" ".join(notes) or None)

    # Step 2: observations in the window for the chosen datastreams only, newest first, one
    # more than wanted: a cut keeps the most recent readings and shows that it cut.
    per_station = min(MAX_RAW_PER_STATION, HOURLY_RAW_BUDGET // len(chosen)) if hourly else limit
    ids = ",".join(str(ds["@iot.id"]) for ds in chosen)
    try:
        data = await client.get_datastreams(
            top=len(chosen),
            filter_=f"id in ({ids})",
            expand=(
                f"{_THING_EXPAND},"
                "Observations($select=phenomenonTime,result;"
                f"$filter=phenomenonTime ge {start_iso} and phenomenonTime le {end_iso};"
                f"$orderby=phenomenonTime desc;"
                f"$top={per_station + 1})"
            ),
        )
    except CircuitOpen:
        raise
    except (httpx.HTTPError, Exception) as exc:
        logger.error("FROST query failed for get_readings_history (observations): %s", exc)
        raise

    withheld = _Withheld()
    built: dict[Any, StationHistory] = {}
    cut_per_station = cut_raw_fetch = False
    for ds in data.get("value", []):
        observations = ds.get("Observations") or []
        if not observations:
            continue
        fetched_all = len(observations) <= per_station
        observations = observations[:per_station]

        thing = ds.get("Thing") or {}
        s_lat, s_lon, dist_km = _distance(lat, lon, thing)
        source = (thing.get("properties") or {}).get("source", "unknown")
        name = public_station_name(thing.get("name", ""))
        unit = (ds.get("unitOfMeasurement") or {}).get("symbol", "")
        param_name = (ds.get("ObservedProperty") or {}).get("name") or canonical.meta.display_name

        kept: list[dict[str, Any]] = []
        near_zero = 0
        for obs in observations:
            if not obs.get("phenomenonTime"):
                continue
            broken = out_of_bounds(param_name, obs.get("result"), source)
            if broken is not None:
                withheld.add(param_name, broken, display_unit(unit), WithheldExample(
                    station_name=name, source=source, value=obs.get("result"), timestamp=obs["phenomenonTime"]))
                continue
            near_zero += below_zero_detail(param_name, obs.get("result"), source) is not None
            kept.append(obs)

        if hourly:
            readings = _hourly_means(kept, unit, drop_oldest_hour=not fetched_all)
            cut_raw_fetch |= not fetched_all
            if len(readings) > limit:
                readings, cut_per_station = readings[-limit:], True
        else:
            cut_per_station |= not fetched_all
            readings = [HistoryReading(timestamp=obs["phenomenonTime"], value=obs.get("result"), unit=unit,
                                       unit_display=display_unit(unit))
                        for obs in reversed(kept)]  # oldest first

        if readings:
            built[ds.get("@iot.id")] = StationHistory(
                station_name=name,
                source=source,
                source_attribution=_get_attribution(source),
                lat=s_lat,
                lon=s_lon,
                distance_km=dist_km,
                readings=readings,
                notes=[f"{near_zero} observation(s) of this official station are just below zero, within its "
                       "measurement uncertainty: read them as about zero, not as a fault"
                       + (" (hourly means include them)" if hourly else "")] if near_zero else [],
            )

    stations, twins_merged = _pick_twins(sensors, built)

    if cut_per_station:
        notes.append(f"Each station keeps its newest {limit} {'hourly means' if hourly else 'readings'} "
                     "(limit sets how many).")
    if cut_raw_fetch:
        notes.append(f"Hourly means come from at most {per_station} observations per station, newest first; "
                     "older hours of a station that reports more often were not fetched. Shorten the window "
                     "for full coverage.")

    result = HistoryResult(
        stations=stations,
        parameter=canonical.value,
        period_start=start_iso,
        period_end=end_iso,
        total_readings=sum(len(st.readings) for st in stations),
        aggregation="hourly" if hourly else "raw",
        withheld=withheld.groups(),
        twins_merged=twins_merged,
    )
    result, budget_note = _fit_byte_budget(result, hourly)
    if budget_note:
        notes.append(budget_note)
    result.truncated = bool(notes)
    result.truncation_note = " ".join(notes) or None
    return result


_ORIGINAL_FIRST = {"samen_meten": 1}  # a republished copy ranks after the original network's


def _ds_source(ds: dict[str, Any]) -> str:
    return str(((ds.get("Thing") or {}).get("properties") or {}).get("source", "unknown"))


def _group_twins(datastreams: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group datastreams (nearest first) by physical sensor; within a group the original network first.

    A Samen Meten copy (twin_key) joins the group of the same sensor from another source.
    Two datastreams of one source stay apart: Sensor.Community splits some stations per
    instrument, and those are two measurements, not copies.
    """
    groups: list[list[dict[str, Any]]] = []
    by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for ds in datastreams:
        key = twin_key(public_station_name((ds.get("Thing") or {}).get("name", "")))
        group = by_key.get(key) if key is not None else None
        if group is not None and _ds_source(ds) not in {_ds_source(g) for g in group}:
            group.append(ds)
            continue
        group = [ds]
        groups.append(group)
        if key is not None and key not in by_key:
            by_key[key] = group
    for group in groups:
        group.sort(key=lambda ds: _ORIGINAL_FIRST.get(_ds_source(ds), 0))
    return groups


def _pick_twins(sensors: list[list[dict[str, Any]]],
                built: dict[Any, StationHistory]) -> tuple[list[StationHistory], int]:
    """One station per physical sensor: the original network's if it has readings, else the copy's.

    The other copies are named in ``also_published_as``, so a client neither counts the
    sensor twice nor misses that another source publishes it. Returns the stations, nearest
    first, and how many copies with readings were left out.
    """
    stations: list[StationHistory] = []
    merged = 0
    for copies in sensors:
        present = [built[ds.get("@iot.id")] for ds in copies if ds.get("@iot.id") in built]
        if not present:
            continue
        keep = present[0]
        merged += len(present) - 1
        keep.also_published_as = [
            TwinStation(source=_ds_source(ds), station_name=public_station_name((ds.get("Thing") or {}).get("name", "")))
            for ds in copies if built.get(ds.get("@iot.id")) is not keep]
        stations.append(keep)
    stations.sort(key=lambda st: _nearest_first(st.distance_km))
    return stations, merged


def _hour_start(value: str) -> datetime.datetime | None:
    when = _parse_time_or_none(value)
    return None if when is None else when.astimezone(datetime.UTC).replace(minute=0, second=0, microsecond=0)


def _hourly_means(observations: list[dict[str, Any]], unit: str, drop_oldest_hour: bool) -> list[HistoryReading]:
    """One mean per UTC hour, oldest first. Non-numeric results are skipped.

    ``drop_oldest_hour``: the raw fetch was cut, so the oldest hour fetched is probably
    incomplete; a mean of part of an hour would be shown as the hour's mean, so it goes.
    """
    buckets: dict[datetime.datetime, list[float]] = {}
    for obs in observations:
        value, hour = obs.get("result"), _hour_start(str(obs.get("phenomenonTime")))
        if hour is not None and _is_number(value):
            buckets.setdefault(hour, []).append(float(value))
    hours = sorted(buckets)
    if drop_oldest_hour and hours:
        hours = hours[1:]
    return [HistoryReading(timestamp=h.strftime("%Y-%m-%dT%H:%M:%SZ"), value=round(sum(buckets[h]) / len(buckets[h]), 3),
                           unit=unit, unit_display=display_unit(unit), samples=len(buckets[h]))
            for h in hours]


def _text_size(result: HistoryResult) -> int:
    """Bytes of the result as the MCP SDK sends it as text (indented JSON)."""
    return len(result.model_dump_json(indent=2).encode())


def _fit_byte_budget(result: HistoryResult, hourly: bool) -> tuple[HistoryResult, str | None]:
    """Cut the oldest readings, across all stations alike, until the answer fits HISTORY_MAX_BYTES."""
    size = _text_size(result)
    if size <= HISTORY_MAX_BYTES:
        return result, None
    oldest = datetime.datetime.min.replace(tzinfo=datetime.UTC)
    times = sorted(((_parse_time_or_none(r.timestamp) or oldest) for st in result.stations for r in st.readings),
                   reverse=True)
    base = _text_size(result.model_copy(update={"stations": []}))
    per_reading = max(1.0, (size - base) / max(1, len(times)))
    keep = max(0, min(len(times), int((HISTORY_MAX_BYTES - base) / per_reading)))
    while True:
        cutoff = times[keep - 1] if keep > 0 else None
        stations = []
        for st in result.stations:
            readings = [r for r in st.readings
                        if cutoff is not None and (_parse_time_or_none(r.timestamp) or oldest) >= cutoff]
            if readings:
                stations.append(st.model_copy(update={"readings": readings}))
        trimmed = result.model_copy(update={"stations": stations,
                                            "total_readings": sum(len(st.readings) for st in stations)})
        if keep == 0 or _text_size(trimmed) <= HISTORY_MAX_BYTES:
            break
        keep = int(keep * 0.9)
    since = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ") if cutoff is not None else "the end of the period"
    advice = "Shorten the window or lower max_stations" + ("" if hourly else ", or use aggregate='hourly'")
    return trimmed, (f"The answer was cut to stay under {HISTORY_MAX_BYTES // 1000} kB: readings before "
                     f"{since} were left out, the newest are kept. {advice}.")


# -- get_data_freshness ------------------------------------------------------------------

FRESH_SECONDS = 3600
STALE_SECONDS = STALE_AFTER_SECONDS  # the observation look-back (plausibility.py)
_STATUS_ORDER = {"fresh": 0, "stale": 1, "offline": 2, "no_data": 3, "unreachable": 4}

# Look-back windows for "the latest observation of a source". One 24-hour window for every
# source, except the ones listed in _NARROW_FIRST. A source with nothing in it is then
# looked up in its datastreams (_latest_datastream_end), which has no time limit.
_FRESHNESS_WINDOWS = (STALE_SECONDS,)
# Sources asked in widening windows, shortest first, stopping at the first hit. Only
# sensor_community: it is the one source whose 24-hour query timed out (eval of 2026-12-10,
# connector #62). A source that lags by an hour or more (Luchtmeetnet publishes hourly,
# Samen Meten 1 to 4 hours late) would only spend its budget on two empty windows first.
_NARROW_FIRST: dict[str, tuple[int, ...]] = {"sensor_community": (900, FRESH_SECONDS, STALE_SECONDS)}


def _parse_phenomenon_time(value: str) -> datetime.datetime:
    start = value.split("/")[0]
    if start.endswith("Z"):
        start = start[:-1] + "+00:00"
    parsed = datetime.datetime.fromisoformat(start)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.UTC)


def _status(age_seconds: int, meta: SourceMeta) -> str:
    """fresh / stale / offline by the source's own delays (sources.py)."""
    if age_seconds < meta.fresh_within_s:
        return "fresh"
    return "stale" if age_seconds < meta.offline_after_s else "offline"


def _age(when: str, now: datetime.datetime) -> int:
    return max(0, int((now - _parse_phenomenon_time(when)).total_seconds()))


# The datastream fallback reads at most this many pages of FROST_MAX_TOP datastreams per
# source. Samen Meten, the largest, had 4,386 datastreams with observations on 2026-12-24
# (a page took about 0.05 s); past the cap the newest of the pages read is returned.
_DATASTREAM_PAGES = 6


async def _latest_observation(client: FrostReadClient, meta: SourceMeta, now: datetime.datetime) -> str | None:
    """The source's latest phenomenonTime within 24 hours, or None.

    One 24-hour query timed out for sensor_community (the eval of 2026-12-10, connector
    #62) while its data came through. The cause is not measured (FROST's database is not
    reachable from here for an EXPLAIN); probably it is the volume: it is the busiest source
    (thousands of datastreams reporting every few minutes), FROST's only time index is per
    datastream (DATASTREAM_ID, PHENOMENON_TIME_START, deploy/frost/README.md), so "newest of
    the last 24 hours over all its datastreams" likely collects and sorts a day of its
    observations. So that source is asked in widening windows (15 minutes, 1 hour, 24
    hours): a live source should answer from the first, a fraction of the rows. Whether this
    fixes the timeout is to be checked on production after deploy. Unbounded it was worse
    for every source: a silent one made FROST read the whole table (30 s+, 2026-12-04).
    """
    flt = f"Datastream/Thing/properties/source eq {_odata_string(meta.key)}"
    for window in _NARROW_FIRST.get(meta.key, _FRESHNESS_WINDOWS):
        since = (now - datetime.timedelta(seconds=window)).strftime("%Y-%m-%dT%H:%M:%SZ")
        obs = await client.get_observations(top=1, orderby="phenomenonTime desc",
                                            filter_=f"{flt} and phenomenonTime ge {since}",
                                            select="phenomenonTime", source=meta.key)
        rows = obs.get("value", [])
        if rows and rows[0].get("phenomenonTime"):
            return str(rows[0]["phenomenonTime"])
    return None


async def _latest_datastream_end(client: FrostReadClient, meta: SourceMeta) -> str | None:
    """The newest end of the source's datastream phenomenonTime intervals, or None.

    FROST keeps each Datastream's phenomenonTime as the span of its observations, so this
    finds the latest observation however old it is, without touching the Observations
    table. Until 1.6.2 a source with nothing in the last 24 hours showed no date at all:
    Kafka (silent since 2026-11-27) and BRO (delivered weeks late) looked empty although
    FROST holds their data (Iust's MCP test, 2026-12-24). The interval cannot be sorted on
    its end ($orderby sorts on the start, nulls first), so the pages are read whole; only
    datastreams with observations (phenomenonTime not null) come back.
    """
    flt = f"Thing/properties/source eq {_odata_string(meta.key)} and phenomenonTime ne null"
    newest: tuple[datetime.datetime, str] | None = None
    for page in range(_DATASTREAM_PAGES):
        res = await client.get_datastreams(top=FROST_MAX_TOP, skip=page * FROST_MAX_TOP, filter_=flt,
                                           select="phenomenonTime", source=meta.key)
        rows = res.get("value", [])
        for row in rows:
            value = row.get("phenomenonTime")
            end = value.split("/")[-1] if isinstance(value, str) else None
            when = _parse_time_or_none(end)
            if end is not None and when is not None and (newest is None or when > newest[0]):
                newest = (when, end)
        if len(rows) < FROST_MAX_TOP:
            break
    return newest[1] if newest else None


async def _latest_time(client: FrostReadClient, meta: SourceMeta, now: datetime.datetime) -> str | None:
    """The source's latest observation time: the last 24 hours first, then its datastreams."""
    when = await _latest_observation(client, meta, now)
    return when if when is not None else await _latest_datastream_end(client, meta)


async def get_data_freshness(client: FrostReadClient) -> FreshnessResult:
    """Latest observation per source, all sources in parallel, each within its budget.

    The status follows the source's own delays (``SourceMeta.fresh_within_s`` and
    ``offline_after_s``): BRO is delivered months late, Kafka every few seconds.
    """
    now = datetime.datetime.now(datetime.UTC)

    async def latest(meta: SourceMeta) -> tuple[str | None, bool]:
        """(latest observation time or None, whether the source has any Things)."""
        when = await _latest_time(client, meta, now)
        if when is not None:
            return when, True
        things = await client.get_things(top=0, count=True, source=meta.key,
                                         filter_=f"properties/source eq {_odata_string(meta.key)}")
        return None, int(things.get("@iot.count", 0)) > 0

    pairs = await _per_source(client, latest)
    _raise_if_all_failed(pairs)

    entries: list[FreshnessEntry] = []
    for meta, result in pairs:
        if isinstance(result, BaseException):
            logger.warning("Freshness query for %s failed: %s", meta.key, _error_name(result))
            entries.append(FreshnessEntry(source=meta.key, source_attribution=meta.attribution,
                                          status="unreachable", error=_error_name(result)))
            continue
        when, has_things = result
        age = _age(when, now) if when is not None else None
        if age is None:
            status = "offline" if has_things else "no_data"
        else:
            status = _status(age, meta)
        entries.append(FreshnessEntry(
            source=meta.key,
            source_attribution=meta.attribution,
            latest_observation=when,
            age_seconds=age,
            status=status,
            fresh_within_seconds=meta.fresh_within_s,
            offline_after_seconds=meta.offline_after_s,
            delay_note=meta.delay_note,
            note=None if has_things else NO_STATIONS_NOTE,
        ))

    entries.sort(key=lambda x: (_STATUS_ORDER.get(x.status, 5), x.age_seconds if x.age_seconds is not None else 10**9))
    return FreshnessResult(sources=entries)
