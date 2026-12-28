"""Pydantic output schemas for MCP tools.

Used as return type annotations so the MCP SDK auto-generates ``outputSchema``
in tool definitions and returns ``structuredContent`` alongside text content.
"""

from __future__ import annotations

from typing import Literal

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
    empty: bool = Field(
        default=False,
        description="True when the source has no stations at all (station_count 0): it is registered here but "
                    "has nothing to read, anywhere. Do not present it as a working source")
    note: str | None = Field(default=None, description="Why the source is empty, in words; null when it is not")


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


class ReadingFlag(BaseModel):
    code: Literal["stale", "outlier", "below_zero"] = Field(
        description="stale: older than its source's offline limit (24 hours for most sources, a year "
                    "for BRO groundwater, see get_data_freshness), not a current value. outlier: far from the official "
                    "stations (or, without one nearby, the other sensors) within the radius; it may be a "
                    "real local peak, but do not present it as typical. below_zero: an official station's "
                    "value just below zero, within its measurement uncertainty: report it as about zero")
    detail: str = Field(description="Why, in words, with the threshold and its source")


class TwinReading(BaseModel):
    """The same physical sensor, published by another source."""

    source: str
    station_name: str
    value: float | int | str | None = None
    timestamp: str | None = None


class Reading(BaseModel):
    parameter: str
    value: float | int | str | None = None
    unit: str
    unit_display: str = Field(default="", description="The unit as people write it (°C, µg/m³): use this when showing a value; unit is the formal UCUM code (Cel, ug/m3)")
    timestamp: str | None = None
    age_seconds: int | None = Field(default=None, description="Age of the reading when the call was made")
    station_name: str
    lat: float | None = None
    lon: float | None = None
    source: str
    source_attribution: str
    distance_km: float | None = Field(default=None, description="Distance from the requested point")
    flags: list[ReadingFlag] = Field(
        default_factory=list,
        description="Reasons to doubt or qualify this reading (stale, outlier, below_zero); empty when "
                    "there are none. Mention "
                    "a flag whenever you show a flagged value")
    also_published_as: list[TwinReading] = Field(
        default_factory=list,
        description="The same physical sensor as published by another source (Samen Meten republishes "
                    "Sensor.Community and Ohnics sensors, usually later and hourly). Merged into this "
                    "reading, the newest, so the sensor is counted once")


class WithheldExample(BaseModel):
    station_name: str
    source: str
    value: float | int | str | None = None
    timestamp: str | None = None


class WithheldGroup(BaseModel):
    """Readings left out of the answer because they are physically impossible."""

    parameter: str
    reason: Literal["outside_physical_bounds"] = "outside_physical_bounds"
    count: int = Field(description="Readings of this parameter left out")
    bounds: str = Field(description="The range a value can physically take, in unit_display")
    unit_display: str = ""
    bounds_source: str = Field(description="Where the bounds come from")
    examples: list[WithheldExample] = Field(default_factory=list, description="Up to 5 of them")


class SourceState(BaseModel):
    source: str
    display_name: str
    status: str = Field(description="fresh, stale or offline as in get_data_freshness, or unknown when "
                                    "it could not be checked")
    latest_observation: str | None = None


class EmptyReason(BaseModel):
    code: Literal["no_source_measures_parameter", "no_station_in_radius", "stations_without_observations",
                  "all_withheld"] = Field(
        description="no_source_measures_parameter: no source in Geo-Insights measures it anywhere. "
                    "no_station_in_radius: sources measure it, none within the radius (see sources and "
                    "their status). stations_without_observations: stations exist in the radius but have "
                    "sent nothing. all_withheld: every reading was outside the physically possible range "
                    "(see withheld)")
    message: str = Field(description="The reason in words, naming the sources")
    sources: list[SourceState] = Field(default_factory=list,
                                       description="The sources that measure the parameter, with their state")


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
    withheld: list[WithheldGroup] = Field(
        default_factory=list,
        description="Readings in the radius left out because they are outside the physically possible "
                    "range, per parameter with the bounds and their source. Say so when you summarise "
                    "the readings; never quote them as measurements")
    twins_merged: int = Field(default=0, description="Readings merged into another source's reading of "
                                                     "the same sensor (see also_published_as)")
    empty_reason: EmptyReason | None = Field(
        default=None, description="Set when readings is empty: why nothing was found")


# -- get_data_freshness ----------------------------------------------------


class FreshnessEntry(BaseModel):
    source: str
    source_attribution: str
    latest_observation: str | None = Field(
        default=None, description="Time of the source's newest observation, however old; null when it has "
                                  "none at all")
    age_seconds: int | None = None
    status: str = Field(description="One of: fresh (latest reading younger than fresh_within_seconds: on "
                                     "time for this source), stale (later than normal, younger than "
                                     "offline_after_seconds), offline (older than that, or stations without "
                                     "any observation), no_data (no stations), unreachable (query failed or "
                                     "timed out)")
    fresh_within_seconds: int | None = Field(
        default=None, description="This source's normal delay: up to this age a reading is on time (1 hour "
                                  "for live sensors, longer for sources that publish late)")
    offline_after_seconds: int | None = Field(
        default=None, description="Past this age the source counts as offline (24 hours for most sources)")
    delay_note: str | None = Field(default=None, description="Why this source publishes late, when it does")
    error: str | None = None
    note: str | None = Field(default=None, description="With status no_data: why, in words")


class FreshnessResult(BaseModel):
    sources: list[FreshnessEntry]


# -- get_readings_history --------------------------------------------------


class HistoryReading(BaseModel):
    timestamp: str = Field(description="The observation time; with hourly aggregation the start of the hour (UTC)")
    value: float | int | str | None = Field(default=None, description="The value; with hourly aggregation the mean of the hour")
    unit: str
    unit_display: str = Field(default="", description="The unit as people write it (°C, µg/m³): use this when showing a value; unit is the formal UCUM code (Cel, ug/m3)")
    samples: int | None = Field(default=None, description="With hourly aggregation: the observations averaged")


class TwinStation(BaseModel):
    """The same physical sensor, published by another source."""

    source: str
    station_name: str


class StationHistory(BaseModel):
    station_name: str
    source: str
    source_attribution: str
    lat: float | None = None
    lon: float | None = None
    distance_km: float | None = Field(default=None, description="Distance from the requested point")
    readings: list[HistoryReading]
    also_published_as: list[TwinStation] = Field(
        default_factory=list,
        description="The same physical sensor as published by another source (Samen Meten republishes "
                    "Sensor.Community and Ohnics sensors). Left out as a station of its own, so the sensor "
                    "is counted once in any average or comparison")
    notes: list[str] = Field(
        default_factory=list,
        description="What to say along with these readings, e.g. official values just below zero that "
                    "mean about zero")


class HistoryResult(BaseModel):
    stations: list[StationHistory]
    parameter: str
    period_start: str
    period_end: str
    total_readings: int = Field(description="Readings (or hourly means) returned, over all stations")
    aggregation: Literal["hourly", "raw"] = Field(
        default="raw", description="hourly: one mean per station per hour; raw: every observation")
    truncated: bool = Field(
        default=False,
        description="Something was left out; truncation_note says what. The newest data is always kept.",
    )
    truncation_note: str | None = Field(
        default=None, description="What was left out and how to narrow the request")
    withheld: list[WithheldGroup] = Field(
        default_factory=list,
        description="Observations left out because they are outside the physically possible range")
    twins_merged: int = Field(default=0, description="Stations left out because they are another source's "
                                                     "copy of a returned station (see also_published_as)")
