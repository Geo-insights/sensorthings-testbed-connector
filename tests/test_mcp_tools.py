"""Tests for MCP server tools.

protects: MCP tool output shapes, parameter resolution, error contracts
fails_when: wrong response structure, missing attribution, bad error shapes
no_claim: FROST query correctness (mocked), real network behavior
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_server import tools as tool_impls
from mcp_server.breaker import CircuitBreaker
from mcp_server.frost_client import CircuitOpen
from mcp_server.schemas import (
    FreshnessResult,
    HistoryResult,
    ParametersResult,
    ReadingsResult,
    SourcesResult,
)


def _ds(ds_id: int, lat: float, lon: float, *, obs: bool = True, name: str | None = None) -> dict:
    """A FROST Datastream row as the readings queries expand it."""
    row: dict = {
        "@iot.id": ds_id,
        "name": f"DS {ds_id}",
        "ObservedProperty": {"name": "PM2.5 concentration"},
        "unitOfMeasurement": {"symbol": "ug/m3"},
        "Thing": {
            "name": name or f"Station {ds_id}",
            "properties": {"source": "luchtmeetnet"},
            "Locations": [{"location": {"type": "Point", "coordinates": [lon, lat]}}],
        },
    }
    if obs:
        row["Observations"] = [{"result": float(ds_id), "phenomenonTime": "2026-12-04T10:00:00Z"}]
    return row


class SourceFrost:
    """A FROST that answers the per-source count and freshness queries.

    counts: source -> (Things, Datastreams); latest: source -> phenomenonTime within the
    last 24 h, None for nothing recent, or an exception to raise.
    """

    def __init__(self, counts: dict[str, tuple[int, int]], latest: dict[str, object] | None = None) -> None:
        self.counts = counts
        self.latest = latest or {}
        self.filters: list[str] = []
        self.breakers: dict[str, CircuitBreaker] = {}

    @staticmethod
    def _source(filter_: str | None) -> str:
        import re

        m = re.search(r"properties/source eq '([^']*)'", filter_ or "")
        return m.group(1) if m else ""

    def source_breaker(self, source: str) -> CircuitBreaker:
        return self.breakers.setdefault(
            source, CircuitBreaker(source, threshold=3, cooldown=60, error=CircuitOpen))

    async def get_things(self, top=1000, skip=0, expand=None, filter_=None, count=False, source=None):  # type: ignore[no-untyped-def]
        self.filters.append(filter_ or "")
        return {"value": [], "@iot.count": self.counts.get(self._source(filter_), (0, 0))[0]}

    async def get_datastreams(self, top=1000, skip=0, expand=None, filter_=None, count=False, source=None):  # type: ignore[no-untyped-def]
        self.filters.append(filter_ or "")
        return {"value": [], "@iot.count": self.counts.get(self._source(filter_), (0, 0))[1]}

    async def get_observations(self, top=100, skip=0, expand=None, filter_=None, orderby=None,  # type: ignore[no-untyped-def]
                               count=False, select=None, source=None):
        self.filters.append(filter_ or "")
        value = self.latest.get(self._source(filter_))
        if isinstance(value, BaseException):
            raise value
        return {"value": [{"phenomenonTime": value}] if value else []}


# -- list_sources ----------------------------------------------------------

@pytest.mark.asyncio
async def test_list_sources_counts_every_known_source():
    """protects=per-source counts; fails_when=a source is missing or miscounted; no_claim=FROST (faked)"""
    from mcp_server.sources import SOURCES

    frost = SourceFrost({"knmi_weather": (2, 5), "luchtmeetnet": (1, 5)})
    result = await tool_impls.list_sources(frost)  # type: ignore[arg-type]
    assert isinstance(result, SourcesResult)
    assert [s.name for s in result.sources] == [s.key for s in SOURCES]
    knmi = next(s for s in result.sources if s.name == "knmi_weather")
    assert (knmi.station_count, knmi.datastream_count) == (2, 5)
    assert "KNMI" in knmi.source_attribution  # the attribution key matches the Thing property
    assert next(s for s in result.sources if s.name == "ohnics").station_count == 0
    assert "properties/source eq 'knmi_weather'" in frost.filters


@pytest.mark.asyncio
async def test_list_sources_circuit_open():
    """protects=circuit breaker propagation; fails_when=no exception raised; no_claim=none"""
    mock_client = AsyncMock()
    mock_client.get_things.side_effect = CircuitOpen("test")
    with pytest.raises(CircuitOpen):
        await tool_impls.list_sources(mock_client)


@pytest.mark.parametrize("source,expected", [
    ("knmi_weather", "KNMI"), ("bro_groundwater", "BRO"), ("kafka", "TGV"),
    ("knmi", "KNMI"), ("bro", "BRO"), ("tgv", "TGV"), ("sensor_community", "ODbL"),
])
def test_attribution_matches_the_connector_source_keys(source: str, expected: str) -> None:
    """fails_when=a reading of a known source gets the generic attribution (CC-BY)."""
    assert expected in tool_impls._get_attribution(source)


# -- get_parameters --------------------------------------------------------

@pytest.mark.asyncio
async def test_get_parameters_returns_all_canonical():
    """protects=all 35 params returned; fails_when=missing params; no_claim=none (in-memory)"""
    from app.sta.canonical import CanonicalDatastream

    result = await tool_impls.get_parameters()
    assert isinstance(result, ParametersResult)
    assert len(result.parameters) == len(CanonicalDatastream)  # all 35, no dedup
    for param in result.parameters:
        assert param.name
        assert param.display_name
        assert param.unit_display
        assert param.unit_ucum  # never empty
        assert isinstance(param.aliases, list)


@pytest.mark.asyncio
async def test_get_parameters_includes_aliases():
    """protects=alias inclusion; fails_when=pm25 alias missing from PM2.5; no_claim=none"""
    result = await tool_impls.get_parameters()
    pm25 = next((p for p in result.parameters if p.name == "pm2_5"), None)
    assert pm25 is not None
    assert "pm25" in pm25.aliases or "pm2.5" in pm25.aliases


@pytest.mark.asyncio
async def test_get_parameters_ucum_codes():
    """protects=UCUM code correctness; fails_when=°C returned as ucum code; no_claim=none"""
    result = await tool_impls.get_parameters()
    temp = next(p for p in result.parameters if p.name == "temperature")
    assert temp.unit_display == "°C"
    assert temp.unit_ucum == "Cel"
    co2 = next(p for p in result.parameters if p.name == "co2")
    assert co2.unit_ucum == "[ppm]"
    noise = next(p for p in result.parameters if p.name == "noise_laeq")
    assert noise.unit_ucum == "dB"


# -- get_latest_readings ---------------------------------------------------

@pytest.mark.asyncio
async def test_get_latest_readings_invalid_coordinates():
    """protects=coordinate validation; fails_when=no error for lat=999; no_claim=FROST (not called)"""
    mock_client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_coordinates"):
        await tool_impls.get_latest_readings(mock_client, lat=999, lon=0)


@pytest.mark.asyncio
async def test_get_latest_readings_invalid_parameter():
    """protects=parameter validation; fails_when=no error for nonexistent param; no_claim=FROST (not called)"""
    mock_client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_parameter"):
        await tool_impls.get_latest_readings(
            mock_client, lat=51.92, lon=4.47, parameter="nonexistent_metric"
        )


@pytest.mark.asyncio
async def test_get_latest_readings_valid_alias():
    """protects=alias resolution in readings; fails_when=pm25 alias rejected; no_claim=FROST query (mocked)"""
    mock_client = AsyncMock()
    mock_client.get_datastreams.return_value = {"value": []}
    result = await tool_impls.get_latest_readings(
        mock_client, lat=51.92, lon=4.47, parameter="pm25"
    )
    # Should not be an error — "pm25" resolves to PM2_5
    assert isinstance(result, ReadingsResult)
    assert result.readings is not None


@pytest.mark.asyncio
async def test_get_latest_readings_response_shape():
    """protects=response structure; fails_when=missing fields; no_claim=FROST data accuracy (mocked)"""
    mock_client = AsyncMock()
    mock_client.get_datastreams.return_value = {"value": [
        {
            "name": "temperature",
            "ObservedProperty": {"name": "temperature"},
            "unitOfMeasurement": {"symbol": "°C"},
            "Thing": {
                "name": "Test Station",
                "properties": {"source": "knmi"},
                "Locations": [{"location": {"coordinates": [4.47, 51.92]}}],
            },
            "Observations": [
                {"result": 18.5, "phenomenonTime": "2026-11-12T10:00:00Z"}
            ],
        }
    ]}

    result = await tool_impls.get_latest_readings(mock_client, lat=51.92, lon=4.47)
    assert isinstance(result, ReadingsResult)
    assert result.count == 1
    reading = result.readings[0]
    assert reading.parameter == "temperature"
    assert reading.value == 18.5
    assert reading.unit == "°C"
    assert reading.source == "knmi"
    assert "KNMI" in reading.source_attribution


@pytest.mark.asyncio
async def test_get_latest_readings_clamps_limit():
    """protects=limit clamping; fails_when=more than 500 readings returned; no_claim=none"""
    mock_client = AsyncMock()
    mock_client.get_datastreams.return_value = {"value": [_ds(i, 51.92, 4.47) for i in range(600)]}
    result = await tool_impls.get_latest_readings(mock_client, lat=51.92, lon=4.47, limit=9999)
    assert result.count == 500


# -- get_data_freshness ----------------------------------------------------

@pytest.mark.asyncio
async def test_get_data_freshness_classifies_status():
    """protects=freshness classification; fails_when=wrong status label; no_claim=time accuracy"""
    import datetime

    now = datetime.datetime.now(datetime.UTC)
    frost = SourceFrost(
        counts={"knmi_weather": (1, 1), "bro_groundwater": (1, 1), "sensor_community": (1, 1)},
        latest={"knmi_weather": (now - datetime.timedelta(minutes=30)).isoformat(),
                "bro_groundwater": (now - datetime.timedelta(hours=12)).isoformat(),
                "sensor_community": None},
    )
    result = await tool_impls.get_data_freshness(frost)  # type: ignore[arg-type]
    assert isinstance(result, FreshnessResult)
    statuses = {r.source: r.status for r in result.sources}
    assert statuses["knmi_weather"] == "fresh"
    assert statuses["bro_groundwater"] == "stale"
    assert statuses["sensor_community"] == "offline"  # a station, nothing in 24 h
    assert statuses["ohnics"] == "no_data"  # no stations
    assert [r.status for r in result.sources][:3] == ["fresh", "stale", "offline"]
    obs_filters = [f for f in frost.filters if f.startswith("Datastream/")]
    assert obs_filters and all("phenomenonTime ge " in f for f in obs_filters)


@pytest.mark.asyncio
async def test_get_data_freshness_marks_unreachable():
    """protects=partial failure resilience; fails_when=entire call fails on one source timeout; no_claim=none"""
    import datetime

    import httpx

    now = datetime.datetime.now(datetime.UTC)
    frost = SourceFrost(counts={"knmi_weather": (1, 1), "bro_groundwater": (1, 1)},
                        latest={"knmi_weather": (now - datetime.timedelta(minutes=5)).isoformat(),
                                "bro_groundwater": httpx.ReadTimeout("timeout")})
    result = await tool_impls.get_data_freshness(frost)  # type: ignore[arg-type]
    by_source = {r.source: r for r in result.sources}
    assert by_source["knmi_weather"].status == "fresh"
    assert by_source["bro_groundwater"].status == "unreachable"
    assert by_source["bro_groundwater"].error == "timeout"


# -- get_readings_history --------------------------------------------------

@pytest.mark.asyncio
async def test_get_readings_history_invalid_coordinates():
    """protects=coordinate validation; fails_when=no error for lat=999; no_claim=FROST (not called)"""
    mock_client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_coordinates"):
        await tool_impls.get_readings_history(
            mock_client, lat=999, lon=0, parameter="temperature", start="2026-11-01T00:00:00Z"
        )


@pytest.mark.asyncio
async def test_get_readings_history_invalid_parameter():
    """protects=parameter validation; fails_when=no error for nonexistent param; no_claim=FROST (not called)"""
    mock_client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_parameter"):
        await tool_impls.get_readings_history(
            mock_client, lat=51.92, lon=4.47, parameter="nonexistent_metric",
            start="2026-11-01T00:00:00Z",
        )


@pytest.mark.asyncio
async def test_get_readings_history_invalid_start_time():
    """protects=start time validation; fails_when=no error for bad date; no_claim=none"""
    mock_client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_start_time"):
        await tool_impls.get_readings_history(
            mock_client, lat=51.92, lon=4.47, parameter="temperature",
            start="not-a-date",
        )


@pytest.mark.asyncio
async def test_get_readings_history_time_window_too_large():
    """protects=30-day max window; fails_when=no error for 60-day range; no_claim=none"""
    mock_client = AsyncMock()
    with pytest.raises(ToolError, match="time_window_too_large"):
        await tool_impls.get_readings_history(
            mock_client, lat=51.92, lon=4.47, parameter="temperature",
            start="2026-09-01T00:00:00Z", end="2026-11-01T00:00:00Z",
        )


@pytest.mark.asyncio
async def test_get_readings_history_valid_alias():
    """protects=alias resolution; fails_when=pm25 alias rejected; no_claim=FROST query (mocked)"""
    mock_client = AsyncMock()
    mock_client.get_datastreams.return_value = {"value": []}
    result = await tool_impls.get_readings_history(
        mock_client, lat=51.92, lon=4.47, parameter="pm25",
        start="2026-11-01T00:00:00Z", end="2026-11-02T00:00:00Z",
    )
    assert isinstance(result, HistoryResult)
    assert result.parameter == "pm2_5"


@pytest.mark.asyncio
async def test_get_readings_history_response_shape():
    """protects=response structure; fails_when=missing fields; no_claim=FROST data accuracy (mocked)"""
    mock_client = AsyncMock()
    mock_client.get_datastreams.return_value = {"value": [
        {
            "@iot.id": 1,
            "name": "temperature",
            "ObservedProperty": {"name": "temperature"},
            "unitOfMeasurement": {"symbol": "°C"},
            "Thing": {
                "name": "Test Station",
                "properties": {"source": "knmi"},
                "Locations": [{"location": {"coordinates": [4.47, 51.92]}}],
            },
            "Observations": [  # FROST answers newest first ($orderby desc)
                {"result": 16.2, "phenomenonTime": "2026-11-01T18:00:00Z"},
                {"result": 18.5, "phenomenonTime": "2026-11-01T12:00:00Z"},
                {"result": 17.0, "phenomenonTime": "2026-11-01T06:00:00Z"},
            ],
        }
    ]}

    result = await tool_impls.get_readings_history(
        mock_client, lat=51.92, lon=4.47, parameter="temperature",
        start="2026-11-01T00:00:00Z", end="2026-11-02T00:00:00Z",
    )
    assert isinstance(result, HistoryResult)
    assert result.truncated is False
    assert result.parameter == "temperature"
    assert result.total_readings == 3
    assert len(result.stations) == 1
    station = result.stations[0]
    assert station.station_name == "Test Station"
    assert station.source == "knmi"
    assert "KNMI" in station.source_attribution
    assert station.lat == 51.92
    assert station.lon == 4.47
    assert len(station.readings) == 3
    assert station.readings[0].value == 17.0
    assert station.readings[0].unit == "°C"


@pytest.mark.asyncio
async def test_get_readings_history_clamps_limit():
    """protects=limit clamping; fails_when=limit>1000 passed to FROST; no_claim=none"""
    mock_client = AsyncMock()
    mock_client.get_datastreams.return_value = {"value": [_ds(1, 51.92, 4.47)]}
    await tool_impls.get_readings_history(
        mock_client, lat=51.92, lon=4.47, parameter="temperature",
        start="2026-11-01T00:00:00Z", end="2026-11-02T00:00:00Z",
        limit=9999,
    )
    call_kwargs = mock_client.get_datastreams.call_args
    expand_str = call_kwargs.kwargs.get("expand", "")
    # The limit is clamped to 1000; one more is asked for, to see whether there are more
    assert "$top=1001)" in expand_str
    assert "$orderby=phenomenonTime desc" in expand_str


@pytest.mark.asyncio
async def test_get_readings_history_cut_keeps_the_newest_readings():
    """protects=a limit cuts the oldest readings and says so (Iust 2026-12-09: it kept the
    oldest, with truncated false); fails_when=order or flag regress; no_claim=FROST paging"""
    ds = _ds(1, 51.92, 4.47)
    ds["Observations"] = [{"result": float(h), "phenomenonTime": f"2026-11-01T{h:02d}:00:00Z"}
                          for h in (23, 22, 21)]  # newest first, limit + 1 rows
    mock_client = AsyncMock()
    mock_client.get_datastreams.return_value = {"value": [ds]}
    result = await tool_impls.get_readings_history(
        mock_client, lat=51.92, lon=4.47, parameter="temperature",
        start="2026-11-01T00:00:00Z", end="2026-11-02T00:00:00Z", limit=2,
    )
    assert [r.value for r in result.stations[0].readings] == [22.0, 23.0]
    assert result.truncated is True


@pytest.mark.asyncio
async def test_get_readings_history_end_defaults_to_now():
    """protects=end default; fails_when=end not approximately now; no_claim=none"""
    import datetime

    mock_client = AsyncMock()
    mock_client.get_datastreams.return_value = {"value": []}
    result = await tool_impls.get_readings_history(
        mock_client, lat=51.92, lon=4.47, parameter="temperature",
        start="2026-11-13T00:00:00Z",
    )
    assert isinstance(result, HistoryResult)
    # period_end should be close to now
    end_dt = datetime.datetime.fromisoformat(result.period_end.replace("Z", "+00:00"))
    now = datetime.datetime.now(datetime.UTC)
    assert abs((now - end_dt).total_seconds()) < 5


# -- FROST query shape and spatial handling (Iust's test report, 2026-12-04) --
# A valid FROST query is proven against a real server in
# tests/integration/test_mcp_frost_queries_it.py; these pin what is sent and how
# the answer is cut and ordered.

ROTTERDAM = (51.92, 4.48)


@pytest.mark.asyncio
async def test_latest_readings_filter_is_two_argument_geo_distance_in_degrees():
    """fails_when=the one-argument geo.distance(... lt metres) that FROST refused comes back"""
    mock_client = AsyncMock()
    mock_client.get_datastreams.return_value = {"value": []}
    await tool_impls.get_latest_readings(mock_client, *ROTTERDAM, radius_km=10, parameter="pm25")
    flt = mock_client.get_datastreams.call_args.kwargs["filter_"]
    assert flt.startswith("geo.distance(Thing/Locations/location, geography'POINT(4.480000 51.920000)') lt 0.14")
    assert "ObservedProperty/name eq 'PM2.5 concentration'" in flt
    assert "substringof" not in flt
    assert " lt 10000" not in flt


@pytest.mark.asyncio
async def test_readings_beyond_the_radius_are_dropped_and_the_rest_sorted_nearest_first():
    mock_client = AsyncMock()
    mock_client.get_datastreams.return_value = {"value": [
        _ds(1, 51.97, 4.48),   # ~5.6 km
        _ds(2, 52.02, 4.48),   # ~11 km: inside FROST's degree circle, outside 10 km
        _ds(3, 51.93, 4.48),   # ~1.1 km
        _ds(4, 51.94, 4.48, obs=False),  # no observation: skipped
    ]}
    result = await tool_impls.get_latest_readings(mock_client, *ROTTERDAM, radius_km=10)
    assert [r.station_name for r in result.readings] == ["Station 3", "Station 1"]
    assert result.readings[0].distance_km == pytest.approx(1.11, abs=0.02)
    assert result.truncated is False


@pytest.mark.asyncio
async def test_a_full_frost_page_sets_truncated():
    mock_client = AsyncMock()
    mock_client.get_datastreams.return_value = {
        "value": [_ds(i, 51.92, 4.48) for i in range(tool_impls.FROST_MAX_TOP)]
    }
    result = await tool_impls.get_latest_readings(mock_client, *ROTTERDAM)
    assert result.truncated is True


@pytest.mark.asyncio
@pytest.mark.parametrize("radius", [0, -5, 50.1])
async def test_radius_out_of_range_is_an_error(radius):
    mock_client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_radius"):
        await tool_impls.get_latest_readings(mock_client, *ROTTERDAM, radius_km=radius)
    with pytest.raises(ToolError, match="invalid_radius"):
        await tool_impls.get_readings_history(mock_client, *ROTTERDAM, parameter="pm25",
                                              start="2026-12-01T00:00:00Z", radius_km=radius)
    mock_client.get_datastreams.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1])
async def test_limit_below_one_is_an_error(limit):
    mock_client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_limit"):
        await tool_impls.get_latest_readings(mock_client, *ROTTERDAM, limit=limit)
    with pytest.raises(ToolError, match="invalid_limit"):
        await tool_impls.get_readings_history(mock_client, *ROTTERDAM, parameter="pm25",
                                              start="2026-12-01T00:00:00Z", limit=limit)


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["2026-12-01T00:00:00Z", "2026-11-30T00:00:00Z"])
async def test_history_end_not_after_start_is_an_error(end):
    mock_client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_time_range"):
        await tool_impls.get_readings_history(mock_client, *ROTTERDAM, parameter="pm25",
                                              start="2026-12-01T00:00:00Z", end=end)
    mock_client.get_datastreams.assert_not_called()


@pytest.mark.asyncio
async def test_history_fetches_observations_for_the_nearest_stations_only():
    """Step 1 lists candidates without observations; step 2 asks for the nearest by id."""
    candidates = [_ds(i, 51.92 + 0.0005 * i, 4.48, obs=False) for i in range(1, 151)]
    mock_client = AsyncMock()
    mock_client.get_datastreams.side_effect = [
        {"value": list(reversed(candidates))},
        {"value": [_ds(2, 51.921, 4.48), _ds(1, 51.9205, 4.48)]},
    ]
    result = await tool_impls.get_readings_history(
        mock_client, *ROTTERDAM, parameter="pm25",
        start="2026-12-04T00:00:00Z", end="2026-12-04T12:00:00Z", radius_km=20,
    )
    first, second = mock_client.get_datastreams.call_args_list
    assert "Observations" not in first.kwargs["expand"]
    assert "ObservedProperty/name eq 'PM2.5 concentration'" in first.kwargs["filter_"]
    ids = second.kwargs["filter_"].removeprefix("id in (").removesuffix(")").split(",")
    assert sorted(int(i) for i in ids) == list(range(1, tool_impls.MAX_HISTORY_STATIONS + 1))
    assert "phenomenonTime ge 2026-12-04T00:00:00Z" in second.kwargs["expand"]
    assert [s.station_name for s in result.stations] == ["Station 1", "Station 2"]


@pytest.mark.asyncio
async def test_history_without_candidates_makes_one_query():
    mock_client = AsyncMock()
    mock_client.get_datastreams.return_value = {"value": []}
    result = await tool_impls.get_readings_history(
        mock_client, *ROTTERDAM, parameter="pm25",
        start="2026-12-04T00:00:00Z", end="2026-12-04T12:00:00Z",
    )
    assert result.stations == []
    assert result.total_readings == 0
    assert mock_client.get_datastreams.call_count == 1


def test_odata_string_doubles_single_quotes():
    assert tool_impls._odata_string("it's") == "'it''s'"
