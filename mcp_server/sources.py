"""The sensor data sources the connector writes to FROST, and their licence attribution.

The keys are the ``properties.source`` values the connector puts on each FROST Thing
(``source_name`` of each polling source in ``app/services``, ``TGV_THING_PROPERTIES`` in
``app/pipeline/kafka_tgv.py``). Until 2026-12-07 the attribution map was keyed "knmi",
"bro" and "tgv", which no Thing carries, so KNMI, BRO and TGV readings went out with the
generic attribution instead of their own licence.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SourceMeta:
    key: str  # Thing properties.source
    display_name: str
    attribution: str


SOURCES: tuple[SourceMeta, ...] = (
    SourceMeta("knmi_weather", "KNMI weather stations",
               "Data: KNMI (Royal Netherlands Meteorological Institute), CC-BY 4.0"),
    SourceMeta("luchtmeetnet", "Luchtmeetnet air quality", "Data: RIVM/Luchtmeetnet, CC-BY 4.0"),
    SourceMeta("samen_meten", "Samen Meten citizen science", "Data: RIVM Samen Meten, CC-BY 4.0"),
    SourceMeta("bro_groundwater", "BRO groundwater levels",
               "Data: BRO (Basisregistratie Ondergrond), CC-BY 4.0"),
    SourceMeta("sensor_community", "Sensor.Community", "Data: Sensor.Community, ODbL"),
    SourceMeta("meet_je_stad", "Meet je Stad", "Data: Meet je Stad, CC-BY-SA 4.0"),
    SourceMeta("kafka", "TGV testbed (Kafka)", "Data: TGV (Testbed Geoconnected Vitality)"),
    SourceMeta("ohnics", "Ohnics", "Data: Ohnics"),
    SourceMeta("levellog", "Levellog", "Data: Levellog"),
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
