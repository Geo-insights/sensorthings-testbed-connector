"""MCP tool implementations for Geo-Insights environmental data.

Each tool queries the FROST SensorThings API and returns structured results
with source attribution for CC-BY compliance.
"""

from __future__ import annotations

import json
import logging
import math
from typing import Any

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from app.sta.canonical import CanonicalDatastream, DatastreamMeta, resolve
from mcp_server.errors import invalid_coordinates, invalid_parameter
from mcp_server.frost_client import CircuitOpen, FrostReadClient
from mcp_server.schemas import (
    FreshnessEntry,
    FreshnessResult,
    HistoryReading,
    HistoryResult,
    ParameterInfo,
    ParametersResult,
    Reading,
    ReadingsResult,
    SourceInfo,
    SourcesResult,
    StationHistory,
)

logger = logging.getLogger(__name__)

# Source attribution for CC-BY compliance (included in every response)
_ATTRIBUTION = {
    "knmi": "Data: KNMI (Royal Netherlands Meteorological Institute), CC-BY 4.0",
    "luchtmeetnet": "Data: RIVM/Luchtmeetnet, CC-BY 4.0",
    "samen_meten": "Data: RIVM Samen Meten, CC-BY 4.0",
    "bro": "Data: BRO (Basisregistratie Ondergrond), CC-BY 4.0",
    "sensor_community": "Data: Sensor.Community, ODbL",
    "meet_je_stad": "Data: Meet je Stad, CC-BY-SA 4.0",
    "tgv": "Data: TGV (Testbed Geoconnected Vitality)",
    "bridge": "Data: Bridge sensors",
    "ohnics": "Data: Ohnics",
    "levellog": "Data: Levellog",
}

_DEFAULT_ATTRIBUTION = "Data: Geo-Insights (geo-insights.nl), various CC-BY sources"


def _get_attribution(source_name: str) -> str:
    key = source_name.lower().replace(" ", "_").replace("-", "_")
    return _ATTRIBUTION.get(key, _DEFAULT_ATTRIBUTION)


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
MAX_HISTORY_STATIONS = 100  # nearest stations whose observations get_readings_history returns
_KM_PER_DEGREE = 111.32
_EARTH_RADIUS_KM = 6371.0088


def _check_radius(radius_km: float) -> None:
    if not (0 < radius_km <= MAX_RADIUS_KM):
        raise ToolError(json.dumps({
            "error": "invalid_radius",
            "message": f"radius_km={radius_km} is outside the allowed range",
            "fix": f"Use a radius greater than 0 and at most {MAX_RADIUS_KM:g} km",
        }))


def _check_limit(limit: int, maximum: int) -> int:
    """Reject a limit below 1; cap one above the documented maximum."""
    if limit < 1:
        raise ToolError(json.dumps({
            "error": "invalid_limit",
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


async def list_sources(client: FrostReadClient) -> SourcesResult:
    """List all environmental data sources with station counts."""
    # Group Things by their source property
    sources: dict[str, dict[str, Any]] = {}
    try:
        things_data = await client.get_things(
            top=1000,
            expand="Locations,Datastreams($count=true;$top=0)",
        )
    except (httpx.HTTPError, Exception) as exc:
        logger.error("FROST query failed for list_sources: %s: %s", type(exc).__name__, exc)
        raise

    for thing in things_data.get("value", []):
        props = thing.get("properties", {})
        source = props.get("source", "unknown")
        if source not in sources:
            sources[source] = {
                "name": source,
                "station_count": 0,
                "datastream_count": 0,
                "source_attribution": _get_attribution(source),
            }
        sources[source]["station_count"] += 1
        ds_count = thing.get("Datastreams@iot.count", 0)
        sources[source]["datastream_count"] += ds_count

    return SourcesResult(
        sources=[SourceInfo(**s) for s in sources.values()]
    )


async def get_parameters() -> ParametersResult:
    """List all available environmental parameters with units and aliases.

    Returns all 35 canonical parameter names. Each is a valid value for the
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
    """Get latest environmental readings near a location."""
    # Validate coordinates
    if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        raise ToolError(json.dumps(invalid_coordinates(lat, lon)))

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
    readings: list[Reading] = []
    for ds in rows:
        observations = ds.get("Observations") or []
        if not observations:
            continue
        thing = ds.get("Thing") or {}
        s_lat, s_lon, dist_km = _distance(lat, lon, thing)
        if not _within(dist_km, radius_km):
            continue

        obs = observations[0]
        source = (thing.get("properties") or {}).get("source", "unknown")
        readings.append(Reading(
            parameter=(ds.get("ObservedProperty") or {}).get("name", ds.get("name", "")),
            value=obs.get("result"),
            unit=(ds.get("unitOfMeasurement") or {}).get("symbol", ""),
            timestamp=obs.get("phenomenonTime"),
            station_name=thing.get("name", ""),
            lat=s_lat,
            lon=s_lon,
            source=source,
            source_attribution=_get_attribution(source),
            distance_km=dist_km,
        ))

    readings.sort(key=lambda r: _nearest_first(r.distance_km))
    readings = readings[:limit]
    return ReadingsResult(
        readings=readings,
        count=len(readings),
        truncated=len(rows) >= FROST_MAX_TOP,
    )


async def get_readings_history(
    client: FrostReadClient,
    lat: float,
    lon: float,
    parameter: str,
    start: str,
    end: str | None = None,
    radius_km: float = 10.0,
    limit: int = 100,
) -> HistoryResult:
    """Get historical environmental readings near a location over a time range."""
    import datetime

    # Validate coordinates
    if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        raise ToolError(json.dumps(invalid_coordinates(lat, lon)))

    # Validate parameter (required, must resolve)
    canonical = resolve(parameter)
    if canonical is None:
        valid = sorted(m.value for m in CanonicalDatastream)
        raise ToolError(json.dumps(invalid_parameter(parameter, valid)))

    # Parse start time
    try:
        start_dt = datetime.datetime.fromisoformat(start)
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=datetime.UTC)
    except (ValueError, TypeError):
        raise ToolError(json.dumps({
            "error": "invalid_start_time",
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
                "message": f"Cannot parse end time '{end}' as ISO 8601",
                "fix": "Use ISO 8601 format, e.g. '2026-11-14T00:00:00Z'",
            })) from None
    else:
        end_dt = now

    if end_dt <= start_dt:
        raise ToolError(json.dumps({
            "error": "invalid_time_range",
            "message": f"end ({end_dt.isoformat()}) is not after start ({start_dt.isoformat()})",
            "fix": "Give an end time later than the start time, or leave end out for 'now'",
        }))

    # Max time window: 30 days
    if (end_dt - start_dt).total_seconds() > 30 * 86400:
        raise ToolError(json.dumps({
            "error": "time_window_too_large",
            "message": "Time window exceeds maximum of 30 days",
            "fix": "Reduce the time range to 30 days or less",
        }))

    _check_radius(radius_km)
    limit = _check_limit(limit, 1000)

    # Format times for OData
    start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    end_iso = end_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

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
    near = near[:MAX_HISTORY_STATIONS]
    truncated = len(rows) >= FROST_MAX_TOP

    if not near:
        return HistoryResult(stations=[], parameter=canonical.value, period_start=start_iso,
                             period_end=end_iso, total_readings=0, truncated=truncated)

    # Step 2: observations in the window for the chosen datastreams only.
    ids = ",".join(str(ds["@iot.id"]) for _, ds in near)
    try:
        data = await client.get_datastreams(
            top=len(near),
            filter_=f"id in ({ids})",
            expand=(
                f"{_THING_EXPAND},"
                "Observations($select=phenomenonTime,result;"
                f"$filter=phenomenonTime ge {start_iso} and phenomenonTime le {end_iso};"
                f"$orderby=phenomenonTime asc;"
                f"$top={limit})"
            ),
        )
    except CircuitOpen:
        raise
    except (httpx.HTTPError, Exception) as exc:
        logger.error("FROST query failed for get_readings_history (observations): %s", exc)
        raise

    # Group results by station (Thing), nearest first
    stations: list[StationHistory] = []
    total_readings = 0
    for ds in data.get("value", []):
        observations = ds.get("Observations") or []
        if not observations:
            continue

        thing = ds.get("Thing") or {}
        s_lat, s_lon, dist_km = _distance(lat, lon, thing)
        source = (thing.get("properties") or {}).get("source", "unknown")
        unit = (ds.get("unitOfMeasurement") or {}).get("symbol", "")

        readings: list[HistoryReading] = []
        for obs in observations:
            ts = obs.get("phenomenonTime")
            if ts:
                readings.append(HistoryReading(
                    timestamp=ts,
                    value=obs.get("result"),
                    unit=unit,
                ))

        if readings:
            total_readings += len(readings)
            stations.append(StationHistory(
                station_name=thing.get("name", ""),
                source=source,
                source_attribution=_get_attribution(source),
                lat=s_lat,
                lon=s_lon,
                distance_km=dist_km,
                readings=readings,
            ))

    stations.sort(key=lambda st: _nearest_first(st.distance_km))
    return HistoryResult(
        stations=stations,
        parameter=canonical.value,
        period_start=start_iso,
        period_end=end_iso,
        total_readings=total_readings,
        truncated=truncated,
    )


async def get_data_freshness(client: FrostReadClient) -> FreshnessResult:
    """Check data freshness per source.

    Never fails entirely — marks individual sources as "unreachable" if the
    FROST query times out, so callers always get a usable response.
    """
    import datetime

    now = datetime.datetime.now(datetime.UTC)

    # Step 1: Get all Things (lightweight, no $expand on Observations)
    try:
        things_data = await client.get_things(top=1000)
    except CircuitOpen:
        raise
    except (httpx.HTTPError, Exception) as exc:
        logger.error("FROST query failed for get_data_freshness (Things): %s: %s", type(exc).__name__, exc)
        raise

    # Group things by source
    sources: dict[str, list[int]] = {}
    for thing in things_data.get("value", []):
        source = thing.get("properties", {}).get("source", "unknown")
        thing_id = thing.get("@iot.id")
        if thing_id is not None:
            sources.setdefault(source, []).append(thing_id)

    # Step 2: For each source, query ONE latest observation (much lighter)
    entries: list[FreshnessEntry] = []
    for source, _thing_ids in sorted(sources.items()):
        attribution = _get_attribution(source)
        try:
            # Get the single most recent observation across all datastreams for this source
            obs_data = await client.get_observations(
                top=1,
                orderby="phenomenonTime desc",
                filter_=f"Datastream/Thing/properties/source eq '{source}'",
            )
            observations = obs_data.get("value", [])
            if observations:
                obs_time_str = observations[0].get("phenomenonTime", "")
                if obs_time_str:
                    obs_time_str_clean = obs_time_str.split("/")[0]
                    if obs_time_str_clean.endswith("Z"):
                        obs_time_str_clean = obs_time_str_clean[:-1] + "+00:00"
                    obs_time = datetime.datetime.fromisoformat(obs_time_str_clean)
                    if obs_time.tzinfo is None:
                        obs_time = obs_time.replace(tzinfo=datetime.UTC)
                    age = int((now - obs_time).total_seconds())
                    if age < 3600:
                        status = "fresh"
                    elif age < 86400:
                        status = "stale"
                    else:
                        status = "offline"
                    entries.append(FreshnessEntry(
                        source=source,
                        source_attribution=attribution,
                        latest_observation=obs_time_str,
                        age_seconds=age,
                        status=status,
                    ))
                else:
                    entries.append(FreshnessEntry(
                        source=source,
                        source_attribution=attribution,
                        status="no_data",
                    ))
            else:
                entries.append(FreshnessEntry(
                    source=source,
                    source_attribution=attribution,
                    status="no_data",
                ))
        except (httpx.HTTPError, Exception) as exc:
            logger.warning("FROST query failed for source %s freshness: %s: %s", source, type(exc).__name__, exc)
            entries.append(FreshnessEntry(
                source=source,
                source_attribution=attribution,
                status="unreachable",
                error=type(exc).__name__,
            ))

    # Sort: fresh first, then stale, then offline, then unreachable
    status_order = {"fresh": 0, "stale": 1, "offline": 2, "no_data": 3, "unreachable": 4}
    entries.sort(key=lambda x: (status_order.get(x.status, 5), x.age_seconds or 999999))
    return FreshnessResult(sources=entries)
