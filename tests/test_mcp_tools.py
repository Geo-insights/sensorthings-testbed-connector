"""Tests for MCP server tools.

protects: MCP tool output shapes, parameter resolution, error contracts
fails_when: wrong response structure, missing attribution, bad error shapes
no_claim: FROST query correctness (mocked), real network behavior
"""

from __future__ import annotations

import datetime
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
    last 24 h, None for nothing recent, or an exception to raise; spans: source -> the
    phenomenonTime intervals of its datastreams with observations (the fallback, however old).
    """

    def __init__(self, counts: dict[str, tuple[int, int]], latest: dict[str, object] | None = None,
                 spans: dict[str, list[str]] | None = None) -> None:
        self.counts = counts
        self.latest = latest or {}
        self.spans = spans or {}
        self.filters: list[str] = []
        self.span_pages: list[tuple[str, int]] = []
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

    async def get_datastreams(self, top=1000, skip=0, expand=None, filter_=None, count=False, source=None,  # type: ignore[no-untyped-def]
                              select=None):
        self.filters.append(filter_ or "")
        if select == "phenomenonTime":
            key = self._source(filter_)
            self.span_pages.append((key, skip))
            return {"value": [{"phenomenonTime": s} for s in self.spans.get(key, [])[skip:skip + top]]}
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
async def test_a_source_without_stations_is_marked_empty_with_a_reason():
    """Meet je Stad and Levellog were listed with station_count 0 and nothing more, as if they worked.
    They stay in the list (no field or item removed), marked empty with a note."""
    frost = SourceFrost({"knmi_weather": (2, 5), "meet_je_stad": (0, 0), "levellog": (0, 0)})
    result = await tool_impls.list_sources(frost)  # type: ignore[arg-type]
    by_name = {s.name: s for s in result.sources}
    for name in ("meet_je_stad", "levellog"):
        empty = by_name[name]
        assert (empty.station_count, empty.empty) == (0, True)
        assert empty.note and "no stations" in empty.note.lower()
    knmi = by_name["knmi_weather"]
    assert (knmi.empty, knmi.note) == (False, None)


@pytest.mark.asyncio
async def test_a_source_that_could_not_be_counted_is_not_called_empty():
    import httpx

    class Failing(SourceFrost):
        async def get_things(self, top=1000, skip=0, expand=None, filter_=None, count=False, source=None):  # type: ignore[no-untyped-def]
            if "levellog" in (filter_ or ""):
                raise httpx.ReadTimeout("timeout")
            return await super().get_things(top, skip, expand, filter_, count, source)

    result = await tool_impls.list_sources(Failing({"knmi_weather": (2, 5)}))  # type: ignore[arg-type]
    levellog = next(s for s in result.sources if s.name == "levellog")
    assert (levellog.available, levellog.station_count, levellog.empty) == (False, None, False)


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
        counts={"knmi_weather": (1, 1), "luchtmeetnet": (1, 1), "sensor_community": (1, 1)},
        latest={"knmi_weather": (now - datetime.timedelta(minutes=30)).isoformat(),
                "luchtmeetnet": (now - datetime.timedelta(hours=12)).isoformat(),
                "sensor_community": None},
    )
    result = await tool_impls.get_data_freshness(frost)  # type: ignore[arg-type]
    assert isinstance(result, FreshnessResult)
    statuses = {r.source: r.status for r in result.sources}
    assert statuses["knmi_weather"] == "fresh"
    assert statuses["luchtmeetnet"] == "stale"
    assert statuses["sensor_community"] == "offline"  # a station, no observation at all
    assert statuses["ohnics"] == "no_data"  # no stations
    assert [r.status for r in result.sources][:3] == ["fresh", "stale", "offline"]
    obs_filters = [f for f in frost.filters if f.startswith("Datastream/")]
    assert obs_filters and all("phenomenonTime ge " in f for f in obs_filters)
    knmi = next(r for r in result.sources if r.source == "knmi_weather")
    assert (knmi.fresh_within_seconds, knmi.offline_after_seconds) == (3600, 86_400)


@pytest.mark.asyncio
@pytest.mark.parametrize(("source", "age", "status"), [
    ("samen_meten", datetime.timedelta(minutes=82), "fresh"),  # Iust's test: stale after 1 h was wrong
    ("samen_meten", datetime.timedelta(hours=8), "stale"),
    ("luchtmeetnet", datetime.timedelta(minutes=90), "fresh"),
    ("luchtmeetnet", datetime.timedelta(hours=4), "stale"),
    ("knmi_weather", datetime.timedelta(minutes=90), "stale"),
])
async def test_freshness_follows_each_sources_normal_delay(source: str, age: datetime.timedelta,
                                                           status: str) -> None:
    """protects=per-source thresholds (Iust's MCP test 2026-12-24); fails_when=a source that publishes
    hours late by design is called stale while on time; no_claim=the delays themselves (sources.py)"""
    now = datetime.datetime.now(datetime.UTC)
    frost = SourceFrost(counts={source: (1, 1)}, latest={source: (now - age).isoformat()})
    result = await tool_impls.get_data_freshness(frost)  # type: ignore[arg-type]
    assert next(e for e in result.sources if e.source == source).status == status


@pytest.mark.asyncio
async def test_a_source_silent_for_weeks_shows_its_last_date_from_the_datastreams():
    """protects=Iust's MCP test 2026-12-24: Kafka sent its last value on 11-27, freshness showed no date;
    fails_when=latest_observation stays null although FROST has observations; no_claim=FROST's own
    upkeep of Datastream phenomenonTime (checked on production 2026-12-24)"""
    frost = SourceFrost(counts={"kafka": (4, 19)}, latest={"kafka": None}, spans={"kafka": [
        "2026-11-27T09:00:00Z/2026-11-27T09:24:27Z",
        "2026-10-01T00:00:00Z/2026-11-26T08:00:00Z",
        "2026-11-27T09:24:00.000Z",  # a single instant
    ]})
    result = await tool_impls.get_data_freshness(frost)  # type: ignore[arg-type]
    kafka = next(e for e in result.sources if e.source == "kafka")
    assert kafka.status == "offline"
    assert kafka.latest_observation == "2026-11-27T09:24:27Z"
    assert kafka.age_seconds is not None and kafka.age_seconds > 20 * 86_400
    assert "Thing/properties/source eq 'kafka' and phenomenonTime ne null" in frost.filters


@pytest.mark.asyncio
async def test_bro_groundwater_delivered_weeks_late_is_fresh():
    """protects=Iust's MCP test 2026-12-24: BRO's 488 stations looked empty; fails_when=a level of 15
    days old (normal for BRO) reads offline or without a date"""
    now = datetime.datetime.now(datetime.UTC)
    end = (now - datetime.timedelta(days=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
    frost = SourceFrost(counts={"bro_groundwater": (488, 488)}, latest={"bro_groundwater": None},
                        spans={"bro_groundwater": [f"2005-03-04T00:00:00Z/{end}", "2004-01-01T00:00:00Z/2005-03-04T00:00:00Z"]})
    result = await tool_impls.get_data_freshness(frost)  # type: ignore[arg-type]
    bro = next(e for e in result.sources if e.source == "bro_groundwater")
    assert (bro.status, bro.latest_observation) == ("fresh", end)
    assert bro.delay_note and "months" in bro.delay_note


@pytest.mark.asyncio
async def test_the_datastream_fallback_reads_every_page_up_to_its_cap():
    """fails_when=the newest end sits on a later page and is missed, or the pages never stop"""
    old = ["2026-01-01T00:00:00Z/2026-02-01T00:00:00Z"] * tool_impls.FROST_MAX_TOP
    frost = SourceFrost(counts={"samen_meten": (1, 1)}, latest={"samen_meten": None},
                        spans={"samen_meten": [*old, "2026-01-01T00:00:00Z/2026-12-01T00:00:00Z"]})
    result = await tool_impls.get_data_freshness(frost)  # type: ignore[arg-type]
    assert next(e for e in result.sources if e.source == "samen_meten").latest_observation == "2026-12-01T00:00:00Z"
    assert [p for p in frost.span_pages if p[0] == "samen_meten"] == [("samen_meten", 0), ("samen_meten", 1000)]

    endless = SourceFrost(counts={"samen_meten": (1, 1)}, latest={"samen_meten": None},
                          spans={"samen_meten": old * 20})
    await tool_impls.get_data_freshness(endless)  # type: ignore[arg-type]
    assert len([p for p in endless.span_pages if p[0] == "samen_meten"]) == tool_impls._DATASTREAM_PAGES


@pytest.mark.asyncio
async def test_freshness_of_a_source_without_stations_explains_no_data():
    now = datetime.datetime.now(datetime.UTC)
    frost = SourceFrost(counts={"knmi_weather": (1, 1)},
                        latest={"knmi_weather": (now - datetime.timedelta(minutes=5)).isoformat()})
    result = await tool_impls.get_data_freshness(frost)  # type: ignore[arg-type]
    by_source = {r.source: r for r in result.sources}
    for name in ("meet_je_stad", "levellog"):
        assert by_source[name].status == "no_data"
        assert by_source[name].note and "no stations" in by_source[name].note.lower()
    assert by_source["knmi_weather"].note is None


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


def _days_ago(days: int) -> str:
    """A start for a call without an end: a fixed date falls out of the 30-day window one day."""
    return (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=days)).isoformat()


@pytest.mark.asyncio
async def test_get_readings_history_end_defaults_to_now():
    """protects=end default; fails_when=end not approximately now; no_claim=none"""
    mock_client = AsyncMock()
    mock_client.get_datastreams.return_value = {"value": []}
    result = await tool_impls.get_readings_history(
        mock_client, lat=51.92, lon=4.47, parameter="temperature",
        start=_days_ago(5),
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
    # The readings query is the first; an empty answer is followed by the empty-reason queries.
    flt = mock_client.get_datastreams.call_args_list[0].kwargs["filter_"]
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
                                              start=_days_ago(5), radius_km=radius)
    mock_client.get_datastreams.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1])
async def test_limit_below_one_is_an_error(limit):
    mock_client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_limit"):
        await tool_impls.get_latest_readings(mock_client, *ROTTERDAM, limit=limit)
    with pytest.raises(ToolError, match="invalid_limit"):
        await tool_impls.get_readings_history(mock_client, *ROTTERDAM, parameter="pm25",
                                              start=_days_ago(5), limit=limit)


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
    assert sorted(int(i) for i in ids) == list(range(1, tool_impls.DEFAULT_HISTORY_STATIONS + 1))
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


# -- Reading quality: withheld, twins, stale, outliers (connector #61) -------------------
# Shapes from the client eval of 2026-12-10 near Amsterdam Centraal (production names).

AMS = (52.3791, 4.9003)


def _iso_ago(minutes: float) -> str:
    import datetime

    t = datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=minutes)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _row(name: str, source: str, prop: str, unit: str, value: object, minutes_ago: float,
         lat: float = 52.3800, lon: float = 4.9000, ds_id: int = 1) -> dict:
    return {
        "@iot.id": ds_id,
        "name": f"{name} - {prop}",
        "ObservedProperty": {"name": prop},
        "unitOfMeasurement": {"symbol": unit},
        "Thing": {"name": name, "properties": {"source": source},
                  "Locations": [{"location": {"type": "Point", "coordinates": [lon, lat]}}]},
        "Observations": [{"result": value, "phenomenonTime": _iso_ago(minutes_ago)}],
    }


class ReadingsFrost(SourceFrost):
    """SourceFrost that also answers the readings query (a Datastreams query with an $expand)."""

    def __init__(self, rows: list[dict], counts: dict[str, tuple[int, int]] | None = None,
                 latest: dict[str, object] | None = None, spans: dict[str, list[str]] | None = None) -> None:
        super().__init__(counts or {}, latest, spans)
        self.rows = rows
        self.obs_filters: list[str] = []

    async def get_datastreams(self, top=1000, skip=0, expand=None, filter_=None, count=False, source=None,  # type: ignore[no-untyped-def]
                              select=None):
        if expand:
            return {"value": self.rows}
        return await super().get_datastreams(top, skip, expand, filter_, count, source, select)

    async def get_observations(self, top=100, skip=0, expand=None, filter_=None, orderby=None,  # type: ignore[no-untyped-def]
                               count=False, select=None, source=None):
        self.obs_filters.append(filter_ or "")
        return await super().get_observations(top, skip, expand, filter_, orderby, count, select, source)


async def _latest(rows: list[dict], **kw: object) -> ReadingsResult:
    return await tool_impls.get_latest_readings(ReadingsFrost(rows, **kw), *AMS, radius_km=5, limit=500)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_impossible_readings_are_withheld_and_counted_with_their_reason():
    """protects=#61: -142.51 °C and 656.8 hPa never reach a client, and are never dropped silently;
    fails_when=an impossible value is returned, or left out without a count and a source;
    no_claim=the bounds themselves (test_mcp_plausibility.py)"""
    result = await _latest([
        _row("GEO_SensorCommunity 68085", "sensor_community", "Air temperature", "Cel", -142.51, 3),
        _row("GEO_SensorCommunity 68085", "sensor_community", "Air pressure", "hPa", 656.83, 3, ds_id=2),
        _row("GEO_SensorCommunity 68085", "sensor_community", "Relative humidity", "%", 81.0, 3, ds_id=3),
    ])
    assert [(r.parameter, r.value) for r in result.readings] == [("Relative humidity", 81.0)]
    withheld = {g.parameter: g for g in result.withheld}
    assert set(withheld) == {"Air temperature", "Air pressure"}
    temp = withheld["Air temperature"]
    assert temp.count == 1 and temp.reason == "outside_physical_bounds"
    assert temp.bounds == "-35 to 45" and temp.unit_display == "°C"
    assert "KNMI" in temp.bounds_source
    assert temp.examples[0].value == -142.51
    assert temp.examples[0].station_name == "SensorCommunity 68085"  # no internal prefix here either


@pytest.mark.asyncio
async def test_an_official_value_just_below_zero_is_kept_as_about_zero():
    """protects=Luchtmeetnet De Zilk SO2 -0.08 µg/m³ (production, 2026-12-10) is measurement noise around
    zero: kept and flagged, never withheld or called a fault; it still counts as a reference;
    fails_when=it is withheld, unflagged, or the same value from a low-cost sensor is kept"""
    result = await _latest([
        _row("GEO_Luchtmeetnet De Zilk-Vogelaarsdreef", "luchtmeetnet", "Sulfur dioxide", "ug/m3", -0.08, 60),
        _row("GEO_SensorCommunity 1", "sensor_community", "Sulfur dioxide", "ug/m3", -0.08, 3, ds_id=2),
    ])
    assert [(r.source, r.value) for r in result.readings] == [("luchtmeetnet", -0.08)]
    flag = result.readings[0].flags[0]
    assert flag.code == "below_zero" and "about zero" in flag.detail and "fault" in flag.detail
    assert [(g.parameter, g.count) for g in result.withheld] == [("Sulfur dioxide", 1)]
    assert result.withheld[0].examples[0].source == "sensor_community"


@pytest.mark.asyncio
async def test_a_sensors_air_pressure_is_not_judged_against_knmi_sea_level_pressure():
    """protects=KNMI reports pressure at sea level, a sensor at its own height: a correct sensor at
    110 m reads about 13 hPa lower; fails_when=it is flagged as an outlier"""
    result = await _latest([
        _row("GEO_KNMI Maastricht", "knmi_weather", "Air pressure", "hPa", 1013.0, 10),
        _row("GEO_SensorCommunity 4711", "sensor_community", "Air pressure", "hPa", 1000.0, 3, ds_id=2),
    ])
    assert all(not r.flags for r in result.readings)


@pytest.mark.asyncio
async def test_station_names_lose_the_internal_prefix():
    """fails_when=a client sees 'GEO_Luchtmeetnet ...'"""
    result = await _latest([_row("GEO_Luchtmeetnet Amsterdam-Oude Schans", "luchtmeetnet", "Nitrogen dioxide",
                                 "ug/m3", 17.5, 60)])
    assert result.readings[0].station_name == "Luchtmeetnet Amsterdam-Oude Schans"


@pytest.mark.asyncio
async def test_a_sensor_published_by_two_sources_is_counted_once():
    """protects=#61 twins: Samen Meten's LTD_68085 is Sensor.Community 68085; the newest reading is kept
    and the other is attached, value and time included; fails_when=both are listed as two sensors,
    or one disappears without a trace; no_claim=that the twin pattern covers every network"""
    result = await _latest([
        _row("GEO_SensorCommunity 68085", "sensor_community", "PM2.5 concentration", "ug/m3", 2.55, 3),
        _row("GEO_SamenMeten LTD_68085", "samen_meten", "PM2.5 concentration", "ug/m3", 7.575, 120, ds_id=2),
        _row("GEO_SamenMeten LTD_68085", "samen_meten", "Relative humidity", "%", 100, 60, ds_id=3),
    ])
    pm = [r for r in result.readings if r.parameter == "PM2.5 concentration"]
    assert len(pm) == 1
    assert (pm[0].source, pm[0].value) == ("sensor_community", 2.55)
    twin = pm[0].also_published_as[0]
    assert (twin.source, twin.station_name, twin.value) == ("samen_meten", "SamenMeten LTD_68085", 7.575)
    assert result.twins_merged == 1
    assert any(r.parameter == "Relative humidity" for r in result.readings)  # no twin: kept as it is


@pytest.mark.asyncio
async def test_the_newer_twin_wins_even_from_samen_meten():
    result = await _latest([
        _row("GEO_Ohnics de-4034", "ohnics", "Air temperature", "Cel", 9.0, 26 * 60),
        _row("GEO_SamenMeten OHN_de-4034", "samen_meten", "Air temperature", "Cel", 10.0, 60, ds_id=2),
    ])
    assert [(r.source, r.value) for r in result.readings] == [("samen_meten", 10.0)]
    assert result.readings[0].also_published_as[0].source == "ohnics"


@pytest.mark.asyncio
async def test_two_instruments_of_one_station_are_not_merged():
    """Sensor.Community splits some stations per instrument: one source, so not a twin."""
    result = await _latest([
        _row("GEO_SensorCommunity 100", "sensor_community", "PM2.5 concentration", "ug/m3", 5.0, 3),
        _row("GEO_SensorCommunity 100", "sensor_community", "PM2.5 concentration", "ug/m3", 6.0, 3, ds_id=2),
    ])
    assert result.count == 2 and result.twins_merged == 0


@pytest.mark.asyncio
async def test_a_reading_older_than_a_day_is_flagged_stale_with_its_age():
    """protects=#61: the 8-day-old 'latest' PM2.5 says so; fails_when=no flag or no age"""
    result = await _latest([
        _row("GEO_SamenMeten GLB_12909873", "samen_meten", "PM2.5 concentration", "ug/m3", 27.1, 8 * 24 * 60),
        _row("GEO_SensorCommunity 8802", "sensor_community", "PM2.5 concentration", "ug/m3", 1.8, 5, ds_id=2),
    ])
    old = next(r for r in result.readings if r.value == 27.1)
    assert [f.code for f in old.flags] == ["stale"]
    assert old.age_seconds is not None and old.age_seconds >= 8 * 86400 - 5
    fresh = next(r for r in result.readings if r.value == 1.8)
    assert fresh.flags == [] and fresh.age_seconds is not None and fresh.age_seconds < 600
    assert "8 days old" in old.flags[0].detail and "24 hours" in old.flags[0].detail


@pytest.mark.asyncio
async def test_a_groundwater_level_weeks_old_is_not_flagged_stale_but_one_years_old_is():
    """protects=BRO's own offline limit in the stale flag; fails_when=every BRO level is flagged stale
    (they all arrive weeks late) or a level from last year is not"""
    weeks, years = 15 * 24 * 60, 400 * 24 * 60
    result = await _latest([
        _row("GEO_BRO GMW1", "bro_groundwater", "Groundwater level", "m", -1.2, weeks),
        _row("GEO_BRO GMW2", "bro_groundwater", "Groundwater level", "m", -1.4, years, ds_id=2),
    ])
    flags = {r.value: [f.code for f in r.flags] for r in result.readings}
    assert flags == {-1.2: [], -1.4: ["stale"]}
    assert "365 days" in next(r for r in result.readings if r.value == -1.4).flags[0].detail


@pytest.mark.asyncio
async def test_a_low_cost_reading_far_from_the_official_stations_is_flagged():
    """protects=#61 outliers against Luchtmeetnet: PM2.5 226.7 next to official 6.4-8.5 is flagged,
    a sensor reading 16 is not, the official stations never are; fails_when=the rule flags too much
    or too little; no_claim=the threshold is a standard (it is ours, sourced in plausibility.py)"""
    result = await _latest([
        _row("GEO_SensorCommunity 32999", "sensor_community", "PM2.5 concentration", "ug/m3", 226.7, 4),
        _row("GEO_SamenMeten HLL_hl_device_441", "samen_meten", "PM2.5 concentration", "ug/m3", 16.2, 60, ds_id=2),
        _row("GEO_Luchtmeetnet Amsterdam-Westerpark", "luchtmeetnet", "PM2.5 concentration", "ug/m3", 6.7, 60, ds_id=3),
        _row("GEO_Luchtmeetnet Amsterdam-Vondelpark", "luchtmeetnet", "PM2.5 concentration", "ug/m3", 8.5, 60, ds_id=4),
    ])
    flagged = {r.value: [f.code for f in r.flags] for r in result.readings}
    assert flagged == {226.7: ["outlier"], 16.2: [], 6.7: [], 8.5: []}
    detail = next(r for r in result.readings if r.value == 226.7).flags[0].detail
    assert "official station" in detail and "7.6" in detail  # the median of 6.7 and 8.5


@pytest.mark.asyncio
async def test_without_an_official_station_outliers_are_judged_against_the_other_sensors():
    rows = [_row(f"GEO_SensorCommunity {i}", "sensor_community", "PM2.5 concentration", "ug/m3", v, 3, ds_id=i)
            for i, v in enumerate([4.0, 6.0, 9.0, 120.0], start=1)]
    result = await _latest(rows)
    assert [r.value for r in result.readings if r.flags] == [120.0]
    # Two sensors alone say nothing about which one is wrong.
    result = await _latest(rows[2:])
    assert all(not r.flags for r in result.readings)


# -- Empty results say why (connector #62) -------------------------------------------------


@pytest.mark.asyncio
async def test_empty_because_the_only_source_is_offline_names_it():
    """protects=#62: water level near Zwolle came back [] with no word; fails_when=no reason, or the
    reason does not name the source and its state; no_claim=FROST (faked)"""
    frost = ReadingsFrost([], counts={"bro_groundwater": (5, 5)}, latest={"bro_groundwater": None})
    result = await tool_impls.get_latest_readings(frost, 52.5168, 6.083, radius_km=50,  # type: ignore[arg-type]
                                                  parameter="water_level")
    reason = result.empty_reason
    assert reason is not None and reason.code == "no_station_in_radius"
    assert [(s.source, s.status) for s in reason.sources] == [("bro_groundwater", "offline")]
    assert "BRO groundwater levels" in reason.message and "Groundwater level" in reason.message
    assert "offline: no observations" in reason.message and "wider radius will not" in reason.message
    assert any("ObservedProperty/name eq 'Groundwater level'" in f and "'bro_groundwater'" in f
               for f in frost.filters)


@pytest.mark.asyncio
async def test_empty_because_no_source_measures_the_parameter():
    frost = ReadingsFrost([], counts={})
    result = await tool_impls.get_latest_readings(frost, *AMS, radius_km=5, parameter="uv_index")  # type: ignore[arg-type]
    assert result.empty_reason is not None
    assert result.empty_reason.code == "no_source_measures_parameter"
    assert "UV index" in result.empty_reason.message


@pytest.mark.asyncio
async def test_empty_because_every_reading_was_impossible():
    result = await _latest([_row("GEO_SensorCommunity 66535", "sensor_community", "Noise level (LAeq)", "dB", 5.0, 3)])
    assert result.readings == []
    assert result.empty_reason is not None and result.empty_reason.code == "all_withheld"
    assert result.withheld[0].count == 1


@pytest.mark.asyncio
async def test_empty_because_the_stations_in_the_radius_have_no_observations():
    row = _row("GEO_BRO B34D0012", "bro_groundwater", "Groundwater level", "m", 1.0, 60)
    row["Observations"] = []
    result = await _latest([row], latest={"bro_groundwater": None})
    assert result.empty_reason is not None
    assert result.empty_reason.code == "stations_without_observations"
    assert result.empty_reason.sources[0].status == "offline"


@pytest.mark.asyncio
async def test_a_non_empty_answer_has_no_empty_reason():
    result = await _latest([_row("GEO_Luchtmeetnet X", "luchtmeetnet", "Ozone", "ug/m3", 36.3, 60)])
    assert result.empty_reason is None


# -- Freshness asks a short window first (connector #62) ----------------------------------


@pytest.mark.asyncio
async def test_freshness_of_a_live_source_needs_one_short_window():
    """protects=the sensor_community timeout fix: a live source is answered from the last 15 minutes,
    not by sorting a day of its observations; fails_when=the first query looks back 24 hours;
    no_claim=FROST's query plan (not measurable here; see _latest_observation)"""
    import datetime

    now = datetime.datetime.now(datetime.UTC)
    frost = ReadingsFrost([], counts={"sensor_community": (1, 1)},
                          latest={"sensor_community": (now - datetime.timedelta(minutes=2)).isoformat()})
    result = await tool_impls.get_data_freshness(frost)  # type: ignore[arg-type]
    assert next(e for e in result.sources if e.source == "sensor_community").status == "fresh"
    sc = [f for f in frost.obs_filters if "'sensor_community'" in f]
    assert len(sc) == 1
    since = datetime.datetime.fromisoformat(sc[0].rsplit("ge ", 1)[1].replace("Z", "+00:00"))
    assert (now - since).total_seconds() == pytest.approx(900, abs=5)


@pytest.mark.asyncio
async def test_freshness_of_a_silent_sensor_community_widens_to_a_day_then_stops():
    frost = ReadingsFrost([], counts={"sensor_community": (3, 3)}, latest={"sensor_community": None})
    result = await tool_impls.get_data_freshness(frost)  # type: ignore[arg-type]
    assert next(e for e in result.sources if e.source == "sensor_community").status == "offline"
    assert len([f for f in frost.obs_filters if "'sensor_community'" in f]) == 3


@pytest.mark.asyncio
async def test_freshness_of_other_sources_asks_one_day_window():
    """protects=a source that lags an hour or more (Luchtmeetnet, Samen Meten) is not slowed down by two
    empty short windows first; fails_when=it gets more than one query, or not the 24-hour one"""
    import datetime

    now = datetime.datetime.now(datetime.UTC)
    frost = ReadingsFrost([], counts={"luchtmeetnet": (1, 1)},
                          latest={"luchtmeetnet": (now - datetime.timedelta(hours=4)).isoformat()})
    result = await tool_impls.get_data_freshness(frost)  # type: ignore[arg-type]
    assert next(e for e in result.sources if e.source == "luchtmeetnet").status == "stale"
    lm = [f for f in frost.obs_filters if "'luchtmeetnet'" in f]
    assert len(lm) == 1
    since = datetime.datetime.fromisoformat(lm[0].rsplit("ge ", 1)[1].replace("Z", "+00:00"))
    assert (now - since).total_seconds() == pytest.approx(86_400, abs=5)


# -- History: hourly means, station count, byte budget (connector #63) ---------------------


def _history_ds(ds_id: int, values_newest_first: list[tuple[str, object]], name: str = "GEO_SensorCommunity 1",
                prop: str = "PM2.5 concentration") -> dict:
    row = _row(name, "sensor_community", prop, "ug/m3", 0, 0, lat=51.92 + 0.001 * ds_id, lon=4.48, ds_id=ds_id)
    row["Observations"] = [{"phenomenonTime": t, "result": v} for t, v in values_newest_first]
    return row


async def _history(rows: list[dict], **kw: object) -> HistoryResult:
    mock_client = AsyncMock()
    mock_client.get_datastreams.side_effect = [{"value": rows}, {"value": rows}]
    args: dict = {"start": "2026-12-04T00:00:00Z", "end": "2026-12-05T00:00:00Z", **kw}
    return await tool_impls.get_readings_history(mock_client, *ROTTERDAM, parameter="pm25", **args)


@pytest.mark.asyncio
async def test_hourly_means_per_hour_with_their_sample_count():
    obs = [("2026-12-04T11:40:00Z", 30.0), ("2026-12-04T11:10:00Z", 10.0),
           ("2026-12-04T10:55:00Z", 4.0), ("2026-12-04T10:05:00Z", 2.0), ("2026-12-04T10:00:00Z", 3.0)]
    result = await _history([_history_ds(1, obs)], aggregate="hourly")
    readings = result.stations[0].readings
    assert [(r.timestamp, r.value, r.samples) for r in readings] == [
        ("2026-12-04T10:00:00Z", 3.0, 3), ("2026-12-04T11:00:00Z", 20.0, 2)]
    assert result.aggregation == "hourly"
    assert result.total_readings == 2
    assert result.truncated is False and result.truncation_note is None
    assert result.stations[0].station_name == "SensorCommunity 1"


@pytest.mark.asyncio
async def test_hourly_drops_the_oldest_hour_when_the_raw_fetch_was_cut(monkeypatch):
    """A cut fetch leaves the oldest hour partial; its mean would be shown as the hour's mean."""
    monkeypatch.setattr(tool_impls, "MAX_RAW_PER_STATION", 3)
    obs = [("2026-12-04T11:40:00Z", 30.0), ("2026-12-04T11:10:00Z", 10.0),
           ("2026-12-04T10:55:00Z", 4.0), ("2026-12-04T10:05:00Z", 2.0)]  # 4 = limit + 1: more exist
    result = await _history([_history_ds(1, obs)], aggregate="hourly")
    assert [r.timestamp for r in result.stations[0].readings] == ["2026-12-04T11:00:00Z"]
    assert result.truncated is True and "not fetched" in (result.truncation_note or "")


@pytest.mark.asyncio
async def test_history_withholds_impossible_observations():
    obs = [("2026-12-04T11:40:00Z", 5000.0), ("2026-12-04T11:10:00Z", 10.0)]
    result = await _history([_history_ds(1, obs)], aggregate="hourly")
    assert [r.value for r in result.stations[0].readings] == [10.0]
    assert result.withheld[0].count == 1 and result.withheld[0].examples[0].value == 5000.0


@pytest.mark.asyncio
@pytest.mark.parametrize(("kw", "error"), [
    ({"aggregate": "daily"}, "invalid_aggregate"),
    ({"max_stations": 0}, "invalid_max_stations"),
    ({"max_stations": tool_impls.MAX_HISTORY_STATIONS + 1}, "invalid_max_stations"),
])
async def test_history_rejects_bad_aggregate_or_station_count(kw, error):
    mock_client = AsyncMock()
    with pytest.raises(ToolError, match=error):
        await tool_impls.get_readings_history(mock_client, *ROTTERDAM, parameter="pm25",
                                              start=_days_ago(5), **kw)
    mock_client.get_datastreams.assert_not_called()


@pytest.mark.asyncio
async def test_history_station_count_is_capped_and_says_so():
    candidates = [_ds(i, 51.92 + 0.0005 * i, 4.48, obs=False) for i in range(1, 9)]
    mock_client = AsyncMock()
    mock_client.get_datastreams.side_effect = [{"value": candidates}, {"value": []}]
    result = await tool_impls.get_readings_history(mock_client, *ROTTERDAM, parameter="pm25",
                                                   start=_days_ago(5), max_stations=3)
    ids = mock_client.get_datastreams.call_args_list[1].kwargs["filter_"]
    assert ids == "id in (1,2,3)"
    assert result.truncated is True and "nearest 3 station(s) are returned of 8" in (result.truncation_note or "")


@pytest.mark.asyncio
async def test_history_answer_stays_under_the_byte_budget_and_keeps_the_newest():
    """protects=#63: 3 days within 5 km gave 175,000 characters (Iust, 2026-12-09); fails_when=the answer
    passes the budget, keeps the oldest data, or truncated/total_readings do not say what happened;
    no_claim=the budget matches every client's limit (Claude Code's default is the reference)"""
    import datetime

    end = datetime.datetime(2026, 12, 5, tzinfo=datetime.UTC)
    rows = [_history_ds(i, [((end - datetime.timedelta(minutes=2 * k)).strftime("%Y-%m-%dT%H:%M:%SZ"), 10.0 + k % 7)
                            for k in range(1000)], name=f"GEO_SensorCommunity {i}") for i in range(1, 6)]
    result = await _history(rows, aggregate="raw", limit=1000)
    size = len(result.model_dump_json(indent=2).encode())
    assert size <= tool_impls.HISTORY_MAX_BYTES
    assert result.truncated is True and "kB" in (result.truncation_note or "")
    assert result.total_readings == sum(len(s.readings) for s in result.stations) > 0
    newest = max(r.timestamp for s in result.stations for r in s.readings)
    assert newest == "2026-12-05T00:00:00Z"
    oldest_kept = min(r.timestamp for s in result.stations for r in s.readings)
    for station in result.stations:  # every station is cut at the same moment
        assert station.readings[0].timestamp >= oldest_kept
        assert station.readings[-1].timestamp == newest


@pytest.mark.asyncio
async def test_history_counts_a_sensor_two_sources_publish_once():
    """protects=#61 twins in history: Sensor.Community 68085 and Samen Meten LTD_68085 lie 1 m apart near
    Amsterdam Centraal (production, 2026-12-10); fails_when=they take two of the station slots, or the
    copy disappears without being named; no_claim=the twin pattern covers every network"""
    sc = _history_ds(1, [("2026-12-04T11:40:00Z", 3.0)], name="GEO_SensorCommunity 68085")
    sm = _history_ds(2, [("2026-12-04T11:00:00Z", 7.5)], name="GEO_SamenMeten LTD_68085")
    sm["Thing"]["properties"]["source"] = "samen_meten"
    sm["Thing"]["Locations"][0]["location"]["coordinates"] = [4.48, 51.9205]
    other = _history_ds(3, [("2026-12-04T11:40:00Z", 9.0)], name="GEO_SensorCommunity 4711")
    mock_client = AsyncMock()
    # The copy is nearest: it still must not take a slot of its own.
    mock_client.get_datastreams.side_effect = [{"value": [sm, sc, other]}, {"value": [sm, sc, other]}]
    result = await tool_impls.get_readings_history(mock_client, *ROTTERDAM, parameter="pm25", aggregate="raw",
                                                   start="2026-12-04T00:00:00Z", end="2026-12-05T00:00:00Z",
                                                   max_stations=2)
    assert [(s.station_name, s.source) for s in result.stations] == [
        ("SensorCommunity 68085", "sensor_community"), ("SensorCommunity 4711", "sensor_community")]
    assert [(t.source, t.station_name) for t in result.stations[0].also_published_as] == [
        ("samen_meten", "SamenMeten LTD_68085")]
    assert result.twins_merged == 1 and result.truncated is False
    ids = mock_client.get_datastreams.call_args_list[1].kwargs["filter_"]
    assert sorted(ids.removeprefix("id in (").removesuffix(")").split(",")) == ["1", "2", "3"]


@pytest.mark.asyncio
async def test_history_falls_back_to_the_copy_when_the_original_has_no_readings():
    sc = _history_ds(1, [], name="GEO_SensorCommunity 68085")
    sm = _history_ds(2, [("2026-12-04T11:00:00Z", 7.5)], name="GEO_SamenMeten LTD_68085")
    sm["Thing"]["properties"]["source"] = "samen_meten"
    result = await _history([sc, sm], aggregate="raw")
    assert [s.source for s in result.stations] == ["samen_meten"]
    assert [t.source for t in result.stations[0].also_published_as] == ["sensor_community"]
    assert result.twins_merged == 0


@pytest.mark.asyncio
async def test_history_keeps_an_official_value_just_below_zero_with_a_note():
    row = _history_ds(1, [("2026-12-04T11:00:00Z", -0.08), ("2026-12-04T10:00:00Z", 1.2)],
                      name="GEO_Luchtmeetnet De Zilk-Vogelaarsdreef", prop="Sulfur dioxide")
    row["Thing"]["properties"]["source"] = "luchtmeetnet"
    mock_client = AsyncMock()
    mock_client.get_datastreams.side_effect = [{"value": [row]}, {"value": [row]}]
    result = await tool_impls.get_readings_history(mock_client, *ROTTERDAM, parameter="so2", aggregate="raw",
                                                   start="2026-12-04T00:00:00Z", end="2026-12-05T00:00:00Z")
    station = result.stations[0]
    assert [r.value for r in station.readings] == [1.2, -0.08]
    assert result.withheld == []
    assert len(station.notes) == 1 and "1 observation(s)" in station.notes[0] and "about zero" in station.notes[0]


@pytest.mark.asyncio
async def test_a_small_history_is_not_cut():
    result = await _history([_history_ds(1, [("2026-12-04T11:40:00Z", 3.0)])], aggregate="raw")
    assert result.truncated is False and result.truncation_note is None


@pytest.mark.asyncio
async def test_a_source_that_could_not_be_counted_is_not_claimed_to_measure_the_parameter():
    """fails_when=a failed count is reported as 'measures this parameter' (a claim without data)"""
    import httpx

    class CountFails(ReadingsFrost):
        async def get_datastreams(self, top=1000, skip=0, expand=None, filter_=None, count=False, source=None,  # type: ignore[no-untyped-def]
                                  select=None):
            if count and source == "luchtmeetnet":
                raise httpx.ReadTimeout("timeout")
            return await super().get_datastreams(top, skip, expand, filter_, count, source, select)

    frost = CountFails([], counts={"bro_groundwater": (5, 5)}, latest={"bro_groundwater": None})
    result = await tool_impls.get_latest_readings(frost, 52.5168, 6.083, radius_km=50,  # type: ignore[arg-type]
                                                  parameter="water_level")
    reason = result.empty_reason
    assert reason is not None
    measures, unchecked = reason.message.split("could not be checked")
    assert "BRO groundwater levels" in measures and "Luchtmeetnet" not in measures
    assert "Luchtmeetnet air quality" in unchecked
    assert {s.source: s.status for s in reason.sources} == {"bro_groundwater": "offline", "luchtmeetnet": "unknown"}
    assert "wider radius will not" not in reason.message  # an unchecked source might have one
