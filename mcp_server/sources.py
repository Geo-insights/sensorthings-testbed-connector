"""The sensor data sources the connector writes to FROST, and their licence attribution.

The keys are the ``properties.source`` values the connector puts on each FROST Thing
(``source_name`` of each polling source in ``app/services``, ``TGV_THING_PROPERTIES`` in
``app/pipeline/kafka_tgv.py``). Until 2026-12-07 the attribution map was keyed "knmi",
"bro" and "tgv", which no Thing carries, so KNMI, BRO and TGV readings went out with the
generic attribution instead of their own licence.
"""

from __future__ import annotations

from dataclasses import dataclass

HOUR = 3600
DAY = 24 * HOUR


@dataclass(frozen=True)
class SourceMeta:
    """One source, with how late its data normally arrives.

    ``fresh_within_s``: a latest observation younger than this is "fresh", i.e. what this
    source normally looks like. ``offline_after_s``: older than this, the source counts as
    "offline"; in between it is "stale" (later than normal). Until 1.6.2 every source was
    fresh under 1 hour and offline after 24 hours, so Samen Meten (published 1 to 4 hours
    late) read stale most of the day and BRO (delivered months late) read offline always
    (Iust's MCP test, 2026-12-24). ``delay_note`` says why a source is slow, for the client.
    """

    key: str  # Thing properties.source
    display_name: str
    attribution: str
    fresh_within_s: int = HOUR
    offline_after_s: int = DAY
    delay_note: str | None = None


SOURCES: tuple[SourceMeta, ...] = (
    SourceMeta("knmi_weather", "KNMI weather stations",
               "Data: KNMI (Royal Netherlands Meteorological Institute), CC-BY 4.0"),
    SourceMeta("luchtmeetnet", "Luchtmeetnet air quality", "Data: RIVM/Luchtmeetnet, CC-BY 4.0",
               fresh_within_s=3 * HOUR,
               delay_note="Luchtmeetnet publishes hourly values, usually one to two hours after the hour."),
    SourceMeta("samen_meten", "Samen Meten citizen science", "Data: RIVM Samen Meten, CC-BY 4.0",
               fresh_within_s=6 * HOUR,
               delay_note="Samen Meten publishes hourly values one to four hours late."),
    SourceMeta("bro_groundwater", "BRO groundwater levels",
               "Data: BRO (Basisregistratie Ondergrond), CC-BY 4.0",
               fresh_within_s=90 * DAY, offline_after_s=365 * DAY,
               delay_note="Owners deliver groundwater levels to the BRO weeks to months after measuring, "
                          "in batches; a latest level of a few weeks old is normal."),
    SourceMeta("sensor_community", "Sensor.Community", "Data: Sensor.Community, ODbL"),
    SourceMeta("meet_je_stad", "Meet je Stad", "Data: Meet je Stad, CC-BY-SA 4.0",
               fresh_within_s=3 * HOUR),
    SourceMeta("kafka", "TGV testbed (Kafka)", "Data: TGV (Testbed Geoconnected Vitality)"),
    SourceMeta("ohnics", "Ohnics", "Data: Ohnics"),
    SourceMeta("levellog", "Levellog", "Data: Levellog", fresh_within_s=6 * HOUR),
)

BY_KEY = {s.key: s for s in SOURCES}

# Names used before the keys above were checked against the connector; still accepted
# for attribution so no reading ever falls back to the generic line by accident.
_ALIASES = {"knmi": "knmi_weather", "bro": "bro_groundwater", "tgv": "kafka"}

DEFAULT_ATTRIBUTION = "Data: Geo-Insights (geo-insights.nl), various CC-BY sources"


def attribution(source: str) -> str:
    key = source.lower().replace(" ", "_").replace("-", "_")
    key = _ALIASES.get(key, key)
    meta = BY_KEY.get(key)
    return meta.attribution if meta else DEFAULT_ATTRIBUTION
