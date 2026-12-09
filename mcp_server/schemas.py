"""Pydantic output schemas for MCP tools.

Used as return type annotations so the MCP SDK auto-generates ``outputSchema``
in tool definitions and returns ``structuredContent`` alongside text content.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

# -- list_sources ----------------------------------------------------------


class SourceInfo(BaseModel):
    name: str = Field(description="Source key, as in the 'source' field of readings")
    display_name: str
    station_count: int | None = Field(description="Stations (FROST Things); null when the source could not be counted")
    datastream_count: int | None
    source_attribution: str
    available: bool = Field(default=True, description="False when this source could not be queried just now")
    error: str | None = None


class SourcesResult(BaseModel):
    sources: list[SourceInfo]


# -- get_parameters --------------------------------------------------------


class ParameterInfo(BaseModel):
    name: str
    display_name: str
    unit_display: str
    unit_ucum: str
    definition_url: str
    aliases: list[str]


class ParametersResult(BaseModel):
    parameters: list[ParameterInfo]


# -- get_latest_readings ---------------------------------------------------


class Reading(BaseModel):
    parameter: str
    value: float | int | str | None = None
    unit: str
    unit_display: str = Field(default="", description="The unit as people write it (°C, µg/m³): use this when showing a value; unit is the formal UCUM code (Cel, ug/m3)")
    timestamp: str | None = None
    station_name: str
    lat: float | None = None
    lon: float | None = None
    source: str
    source_attribution: str
    distance_km: float | None = Field(default=None, description="Distance from the requested point")


class ReadingsResult(BaseModel):
    readings: list[Reading]
    count: int
    center_lat: float | None = Field(default=None, description="The requested point")
    center_lon: float | None = Field(default=None, description="The requested point")
    radius_km: float | None = Field(default=None, description="The requested radius")
    truncated: bool = Field(
        default=False,
        description="More datastreams lie in the radius than one query can scan; "
                    "results may miss some nearby stations. Narrow the radius or add a parameter.",
    )


# -- get_data_freshness ----------------------------------------------------


class FreshnessEntry(BaseModel):
    source: str
    source_attribution: str
    latest_observation: str | None = None
    age_seconds: int | None = None
    status: str = Field(description="One of: fresh (latest reading <1h old), stale (<24h), offline (nothing in "
                                    "the last 24h), no_data (no stations), unreachable (query failed or timed out)")
    error: str | None = None


class FreshnessResult(BaseModel):
    sources: list[FreshnessEntry]


# -- get_readings_history --------------------------------------------------


class HistoryReading(BaseModel):
    timestamp: str
    value: float | int | str | None = None
    unit: str
    unit_display: str = Field(default="", description="The unit as people write it (°C, µg/m³): use this when showing a value; unit is the formal UCUM code (Cel, ug/m3)")


class StationHistory(BaseModel):
    station_name: str
    source: str
    source_attribution: str
    lat: float | None = None
    lon: float | None = None
    distance_km: float | None = Field(default=None, description="Distance from the requested point")
    readings: list[HistoryReading]


class HistoryResult(BaseModel):
    stations: list[StationHistory]
    parameter: str
    period_start: str
    period_end: str
    total_readings: int
    truncated: bool = Field(
        default=False,
        description="Something was left out: a station had more readings in the window than limit "
                    "(each station keeps its newest limit readings), or more stations lie in the radius "
                    "than are returned. Raise limit, shorten the window or narrow the radius.",
    )
