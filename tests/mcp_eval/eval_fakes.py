"""Fake Supabase and FROST for the offline golden-question eval.

Unlike the contract fakes (two measures, one municipality), these serve the production
catalogue as it was on 2026-12-11 (catalog_snapshot.json, after the measure_miner#37
recompute; the policy rows after #36's clean-up, with its issuer_level column; the grass-paver
performance rows as corrected on 2026-12-13, its heat score still the snapshot's 27) and seed
the bad shapes still on production, so the offline eval meets the same problems the live
one does:

- measure costs in four unit bases, several capex rows for one measure, no per-m2 price
  for trees (and the owner's tree prices in geometry_template.unit_prices);
- duplicate performance rows (street-tree cooling 1.7 and 2.0, rain-garden retention 20
  and 150);
- policy rows: an Utrecht subsidy condition linked to seven measures and a provincial
  (prb-) one linked to six;
- sensors near Amsterdam Centraal at -142.51 C, 656.83 hPa, PM2.5 226.7 and 5 dB(A), a
  "latest" PM2.5 reading eight days old, Samen Meten's copy (LTD_68085) of Sensor.Community
  68085, and production's internal GEO_ prefix on every Thing name; no water-level sensor
  within 50 km of Zwolle, and BRO groundwater as the only source of water levels;
- enough PM2.5 stations around Rotterdam to show how large a history answer can get.

PostgREST's order is undefined without an ``order`` parameter. These fakes make that
visible: a list requested without an order comes back in a different order on every
request, so a tool that forgets to order its reads is caught by the determinism checks.
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import math
import re
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote_plus, urlparse

import httpx

SNAPSHOT_PATH = Path(__file__).with_name("catalog_snapshot.json")
PLACE_NEED: dict[str, Any] = json.loads(
    Path(__file__).with_name("place_need_snapshot.json").read_text(encoding="utf-8"))
SUPABASE_URL = "http://supabase.eval"
FROST_BASE = "http://frost.eval/FROST-Server/v1.1"

_NS = uuid.UUID("6f1f7e9c-1d2a-4c55-9d1e-2b8f3c4a5d60")


def measure_id(slug: str) -> str:
    return str(uuid.uuid5(_NS, slug))


def load_snapshot() -> dict[str, Any]:
    return dict(json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8")))


MUNICIPALITIES = [
    {"cbs_code": "GM0344", "name": "Utrecht", "province": "Utrecht", "population": 374238, "area_km2": 99.2},
    {"cbs_code": "GM0353", "name": "IJsselstein", "province": "Utrecht", "population": 34000, "area_km2": 21.5},
    {"cbs_code": "GM0014", "name": "Groningen", "province": "Groningen", "population": 243000, "area_km2": 197.9},
    {"cbs_code": "GM0599", "name": "Rotterdam", "province": "Zuid-Holland", "population": 670610, "area_km2": 324.1},
    {"cbs_code": "GM0363", "name": "Amsterdam", "province": "Noord-Holland", "population": 931000, "area_km2": 219.3},
    {"cbs_code": "GM0193", "name": "Zwolle", "province": "Overijssel", "population": 132000, "area_km2": 119.3},
    {"cbs_code": "GM0310", "name": "De Bilt", "province": "Utrecht", "population": 43700, "area_km2": 67.1},
]

# (lat, lon, row) of buurten the eval questions ask about; mcp_context_at answers with the
# one containing the point, here: the nearest within 2 km.
BUURTEN = [
    (52.0905, 5.0960, {"buurt_code": "BU03440123", "buurt_name": "Lombok-West", "wijk_code": "WK034401",
                       "gemeente_code": "GM0344", "gemeente_name": "Utrecht", "population_density": 17750.0,
                       # As CBS gives it (x 1 000 euro); 31.4 is the value of the report that had no unit.
                       "avg_income": 31.4}),
    (53.2194, 6.5665, {"buurt_code": "BU00140000", "buurt_name": "Binnenstad-Zuid", "wijk_code": "WK001400",
                       "gemeente_code": "GM0014", "gemeente_name": "Groningen", "population_density": 9800.0}),
    (51.9225, 4.4792, {"buurt_code": "BU05990110", "buurt_name": "Stadsdriehoek", "wijk_code": "WK059901",
                       "gemeente_code": "GM0599", "gemeente_name": "Rotterdam", "population_density": 9000.0}),
    (52.3791, 4.9003, {"buurt_code": "BU03630000", "buurt_name": "Burgwallen-Oude Zijde", "wijk_code": "WK036300",
                       "gemeente_code": "GM0363", "gemeente_name": "Amsterdam", "population_density": 7000.0}),
    # A leafy suburb, the contrast to Lombok: half of it is under trees.
    (52.1400, 5.2050, {"buurt_code": "BU03100601", "buurt_name": "Bilthoven Noord I", "wijk_code": "WK031006",
                       "gemeente_code": "GM0310", "gemeente_name": "De Bilt", "population_density": 1800.0}),
]

# bgi_catalog.mcp_site_context (platform migration 071) for the buurten above, with the
# address density and its national percentile as production held them on 2026-12-10 (Bilthoven's
# is an estimate). None
# of these points or buurten lies in a whitelisted layer on production (natura2000,
# groundwater protection, the RCE protected townscapes), so each answers with the one row
# carrying the buurt fields.
SITE_FIGURES = {"BU03440123": (4517.0, 96.6), "BU00140000": (7001.0, 98.7), "BU05990110": (7013.0, 98.7),
                "BU03630000": (6777.0, 98.5), "BU03100601": (900.0, 45.0)}

# bgi_catalog.mcp_place_need (platform migration 074): indicator -> (label, unit, source, licence,
# dataset version), in its order; the values are in place_need_snapshot.json. The fake buurt
# BU03630000 (no such CBS code) has none, which is how the function answers without data.
_DASHBOARD = ("Klimaateffectatlas Buurtdashboard (CAS)", "CC BY 4.0", "Buurt2024BuurtdashboardDataset20261209")
PLACE_INDICATORS: dict[str, tuple[str, str, str, str, str]] = {
    "pet_mean_c": ("Perceived temperature (PET) on a hot summer afternoon, buurt mean", "°C",
                   "Klimaateffectatlas (CAS), Gevoelstemperatuur buurtniveau 2022", "CC BY 4.0",
                   "kea_public:GevoelstemperatuurBuurt_2022"),
    "uhi_mean_c": ("Urban heat island, summer mean, buurt mean", "°C", "RIVM, Stedelijk hitte-eiland effect",
                   "Public Domain Mark 1.0", "ank__Stedelijk_hitte_eiland_effect_01062022_v2"),
    "sealed_pct": ("Sealed surface: paving and buildings together", "% of land area", *_DASHBOARD),
    "open_ground_pct": ("Open ground: land that is not paved or built on", "% of land area", *_DASHBOARD),
    "paved_pct": ("Paved surface, buildings not included", "% of land area", *_DASHBOARD),
    "canopy_pct": ("Tree canopy: vegetation higher than 3 m", "% of land area", *_DASHBOARD),
    "green_pct": ("Green: tree canopy, shrubs and grass", "% of land area", *_DASHBOARD),
    "rain_flooded_buildings_pct": ("Buildings with more than 20 cm of water against the facade in a cloudburst",
                                   "% of buildings", *_DASHBOARD),
}


def place_need_rows(level: str, code: str, name: str, gemeente: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The rows of mcp_place_need: one with the area, then one per indicator (NULL values without data)."""
    entry = PLACE_NEED["buurten" if level == "buurt" else "gemeenten"].get(code) or {}
    area = {"level": level, "area_code": code, "area_name": name, "gemeente_code": gemeente["cbs_code"],
            "gemeente_name": gemeente["name"], "buurt_count": 1 if level == "buurt" else entry.get("buurt_count"),
            "residents": entry.get("residents")}
    empty = dict.fromkeys(("residents_covered", "indicator", "label", "value", "unit", "pct", "pct_p10", "pct_p90",
                           "source", "source_year", "licence", "dataset_version"))
    rows = [{**area, **empty}]
    for indicator, (label, unit, source, licence, version) in PLACE_INDICATORS.items():
        value, pct, p10, p90, covered = [*(entry.get("values", {}).get(indicator) or []), *[None] * 5][:5]
        rows.append({**area, "residents_covered": covered, "indicator": indicator, "label": label, "value": value,
                     "unit": unit, "pct": pct, "pct_p10": p10, "pct_p90": p90, "source": source,
                     "source_year": "2025", "licence": licence, "dataset_version": version})
    return rows


# measure_constraints rows on production (2026-12-10) for the whitelisted layers, as
# (slug, constraint code, compatibility, explanation).
CONSTRAINTS = [
    ("bioswale-street", "groundwater_protection", "incompatible", "No infiltration in protection zone"),
    ("rain-garden", "groundwater_protection", "incompatible",
     "Infiltration measures are not allowed in groundwater protection zones"),
    ("wadi-infiltration-swale", "groundwater_protection", "incompatible",
     "Wadis infiltrate to ground — prohibited in GW protection zones"),
    ("extensive-green-roof", "monument_zone", "incompatible", "Heritage protection zone"),
    ("street-trees-large-canopy", "monument_zone", "incompatible", "Heritage protection zone"),
    ("tree-trench", "monument_zone", "conditional", "Tree trenches may require permits in monument zones."),
]

# Where the rows below come from: (region in conditions, evidence country, title, created day,
# mined by the LLM extraction, whose citations do not hold).
_MVP = (None, "NL", "Original UrbanAdapt MVP catalog estimates", "2026-02-27", False)
_NPDES = ("US", "United States", "NPDES: Stormwater Best Management Practice, Bioretention", "2026-09-17", True)
_GMB_TREES = ("NL", "NL", "gmb-2024-50428", "2026-11-05", True)
_GMB_GARDEN = (None, "NL", "gmb-2024-385828", "2026-11-11", True)
_COEFFICIENT = (None, None, None, "2026-11-07", False)  # computed from the surface mix: no evidence row
_Source = tuple[str | None, str | None, str | None, str, bool]

# measure_performance rows as on production (parameter, typical, min, max, confidence, source).
PERFORMANCE: dict[str, list[tuple[str, float, float | None, float | None, str, _Source]]] = {
    "grass-paver-grid": [
        ("cooling_effect_deg_c", 0.6, None, None, "literature_coefficient", _COEFFICIENT),
        ("infiltration_rate_mm_hr", 32.5, None, None, "literature_coefficient", _COEFFICIENT),
        ("retention_capacity_mm", 15.0, None, None, "literature_coefficient", _COEFFICIENT),
    ],
    "rain-garden": [
        ("cooling_effect_deg_c", 1.7, None, None, "literature_coefficient", _COEFFICIENT),
        ("infiltration_rate_mm_hr", 16.0, None, None, "literature_coefficient", _COEFFICIENT),
        ("retention_capacity_mm", 20, 15, 30, "medium", _MVP),
        ("retention_capacity_mm", 150, 150, 300, "medium", _NPDES),
        ("typical_lifespan_years", 22, 20, 25, "medium", _GMB_GARDEN),
    ],
    "street-trees-large-canopy": [
        ("cooling_effect_deg_c", 1.7, 0.7, 2.7, "high", _GMB_TREES),
        ("cooling_effect_deg_c", 2.0, 1.0, 3.5, "medium", _MVP),
        ("infiltration_rate_mm_hr", 10.0, None, None, "literature_coefficient", _COEFFICIENT),
        ("retention_capacity_mm", 25.0, None, None, "literature_coefficient", _COEFFICIENT),
        ("typical_lifespan_years", 12.5, 10, 15, "medium", _GMB_TREES),
    ],
    "wadi-infiltration-swale": [
        ("cooling_effect_deg_c", 1.35, None, None, "literature_coefficient", _COEFFICIENT),
    ],
}
_UNITS = {"cooling_effect_deg_c": ("°C", "Cooling effect"), "infiltration_rate_mm_hr": ("mm/h", "Infiltration rate"),
          "retention_capacity_mm": ("mm", "Retention capacity"), "typical_lifespan_years": ("a", "Typical lifespan")}


def _policy(code: str, name: str, rtype: str, text: str, doc: str, date: str, slugs: list[str],
            amount: float | None = None, unit: str | None = None, applies_to: str | None = None,
            activity: str | None = None, valid_until: str | None = None,
            probably_ended_from: str | None = None, validity_source: str | None = None) -> list[dict[str, Any]]:
    """One rule as PostgREST returns it: one row per linked measure."""
    return [{
        "gemeente_code": code, "gemeente_name": name, "requirement_type": rtype, "requirement_text": text,
        "document_title": doc, "document_date": date,
        "document_identifier": doc, "source_url": f"https://zoek.officielebekendmakingen.nl/{doc}.html",
        "subsidy_amount": amount, "subsidy_unit": unit, "quantitative_value": None, "quantitative_unit": None,
        "issuer_level": {"gmb": "gemeente", "prb": "provincie"}[doc.split("-")[0]],
        "applies_to": applies_to, "activity": activity,
        "valid_until": valid_until, "probably_ended_from": probably_ended_from,
        "validity_source": validity_source, "extracted_at": "2026-11-20T10:00:00+00:00", "slug": slug,
    } for slug in slugs]


POLICY_ROWS: list[dict[str, Any]] = [
    # Rotterdam after #36 (2026-12-11): the tree subsidy on the tree measures, the roof one on
    # the roofs (before, both were linked to blue-roof only).
    *_policy("GM0599", "Rotterdam", "incentive", "€ 10,- per boom, genoemd in de bijlage", "gmb-2021-479044",
             "2021-12-29", ["street-trees-large-canopy", "tree-trench"], 10.0, "EUR/boom"),
    *_policy("GM0599", "Rotterdam", "incentive",
             "Subsidie voor groenoppervlak op daken dat minimaal 30 liter water per m2 bergt: € 10 per m2",
             "gmb-2021-479044", "2021-12-29",
             ["blue-roof", "extensive-green-roof", "intensive-green-roof", "sedum-moss-roof-lightweight"],
             10.0, "EUR/m2"),
    # The same scheme's ceiling for 2021/2022, ended: the roof subsidy above has no end date of its
    # own, so it is possibly expired. Linked to blue-roof only, so a question about the green roof
    # does not read it with the rule it warns about.
    *_policy("GM0599", "Rotterdam", "incentive", "Het subsidieplafond voor 2021 en 2022 bedraagt € 500.000",
             "gmb-2021-479044", "2021-12-29", ["blue-roof"], applies_to="whole_scheme",
             activity="Subsidieplafond", valid_until="2022-12-31"),
    # A sewerage plan for 2019-2023 with no proven end (the scope review found no stop day in CVDR):
    # probably expired since 2024-01-01, on the evidence of its title, and still validity unknown.
    *_policy("GM0599", "Rotterdam", "mandate", "Hemelwater van nieuwe daken wordt op eigen terrein geborgen",
             "gmb-2019-310001", "2019-05-02", ["underground-water-storage", "infiltration-crate-tank"],
             applies_to="measures", activity="Hemelwaterberging op eigen terrein",
             probably_ended_from="2024-01-01",
             validity_source="periode in de titel: Gemeentelijk Rioleringsplan Rotterdam 2019-2023"),
    # A regulation that went on without one sentence: that rule has its own end, the other holds.
    *_policy("GM0599", "Rotterdam", "incentive", "Subsidie voor het afkoppelen van een regenpijp: € 50 per stuk",
             "gmb-2022-310002", "2022-03-01", ["infiltration-crate-tank"], 50.0, "EUR/stuk",
             applies_to="measures", activity="Afkoppelen met een infiltratievoorziening op eigen terrein",
             valid_until="2023-06-30",
             validity_source="tekst niet meer in CVDR700002_2, in werking 2023-07-01 (CVDR)"),
    *_policy("GM0599", "Rotterdam", "incentive", "Subsidie voor een wadi op eigen terrein: € 15 per m2",
             "gmb-2022-310002", "2022-03-01", ["wadi-infiltration-swale"], 15.0, "EUR/m2",
             applies_to="measures", activity="De aanleg van een wadi op eigen terrein"),
    # Utrecht after the scope review (measure_miner reports/policy_scope): a condition of the whole
    # city scheme, still linked to the seven measures it pays for; a rule for something that is no
    # measure, which keeps its old links in the table; the province's roof rule, now on the roof
    # only (before, on six measures); and one roof rule nobody reviewed.
    *_policy("GM0344", "Utrecht", "mandate", "De voorzieningen moeten minimaal 5 jaar in stand worden gehouden",
             "gmb-2024-522698", "2024-12-17",
             ["bioswale-street", "extensive-green-roof", "green-bus-stop", "infiltration-crate-tank",
              "permeable-pavement", "underground-water-storage", "wadi-infiltration-swale"],
             applies_to="whole_scheme", activity="Verplichtingen van de subsidieontvanger"),
    *_policy("GM0344", "Utrecht", "incentive", "€ 20,00 per m2 voor het afkoppelen van dakvlakken en het "
             "transporteren van het regenwater naar een bestaande bergingsvoorziening", "gmb-2024-522698", "2024-12-17",
             ["bioswale-street", "extensive-green-roof", "green-bus-stop", "infiltration-crate-tank",
              "permeable-pavement", "underground-water-storage", "wadi-infiltration-swale"], 20.0, "EUR/m2",
             applies_to="other_activity", activity="Dakvlakken afkoppelen naar een bestaande bergingsvoorziening"),
    *_policy("GM0344", "Utrecht", "recommendation", "de wateropslag is minimaal 35 liter per m2",
             "prb-2025-1735", "2025-02-10", ["extensive-green-roof"],
             applies_to="measures", activity="De aanleg van een biodivers groen dak"),
    *_policy("GM0344", "Utrecht", "incentive", "Subsidie groene daken: 50% van de kosten, maximaal € 30 per m2",
             "gmb-2024-123456", "2024-03-01", ["extensive-green-roof"], 30.0, "EUR/m2"),
    # Groningen: one hemelwaterverordening, linked to one measure.
    *_policy("GM0014", "Groningen", "mandate", "Hemelwater wordt op eigen terrein verwerkt: groen, tenzij",
             "gmb-2024-80879", "2024-02-15", ["infiltration-crate-tank"]),
]

PM25, PM10 = "PM2.5 concentration", "PM10 concentration"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(microsecond=0)


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _station(sid: int, name: str, source: str, lat: float, lon: float,
             streams: list[tuple[str, str, float, int]]) -> dict[str, Any]:
    """streams: (observed property, unit symbol, latest value, age of the latest value in minutes)."""
    return {"id": sid, "name": name, "source": source, "lat": lat, "lon": lon, "streams": streams}


# Around Amsterdam Centraal, values and Thing names (with the internal GEO_ prefix) as
# get_latest_readings returned them on 2026-12-10. LTD_68085 is Samen Meten's copy of
# Sensor.Community 68085, a few minutes behind it.
AMSTERDAM_STATIONS = [
    _station(1, "GEO_SensorCommunity 68085", "sensor_community", 52.3714, 4.8815,
             [("Air temperature", "Cel", -142.51, 3), ("Air pressure", "hPa", 656.83, 3),
              ("Relative humidity", "%", 81.0, 3), (PM25, "ug/m3", 2.55, 4)]),
    _station(2, "GEO_SamenMeten LTD_68085", "samen_meten", 52.371, 4.882,
             [("Air temperature", "Cel", -142.51, 7), ("Air pressure", "hPa", 656.83, 7),
              ("Relative humidity", "%", 100.0, 7), (PM25, "ug/m3", 7.575, 120)]),
    _station(3, "GEO_SensorCommunity 32999", "sensor_community", 52.3770, 4.9050,
             [(PM25, "ug/m3", 226.7, 4), (PM10, "ug/m3", 246.18, 4)]),
    _station(4, "GEO_SensorCommunity 11111", "sensor_community", 52.3750, 4.8900,
             [(PM25, "ug/m3", 12.0, 5), (PM10, "ug/m3", 18.0, 5)]),
    _station(5, "GEO_SensorCommunity 22222", "sensor_community", 52.3850, 4.9100,
             [(PM25, "ug/m3", 4.1, 6), (PM10, "ug/m3", 7.5, 6)]),
    _station(6, "GEO_SensorCommunity 22223", "sensor_community", 52.3700, 4.8800,
             [(PM25, "ug/m3", 27.9, 2), (PM10, "ug/m3", 31.0, 2)]),
    _station(7, "GEO_Luchtmeetnet Amsterdam-Vondelpark", "luchtmeetnet", 52.3597, 4.8663,
             [(PM25, "ug/m3", 8.5, 40), (PM10, "ug/m3", 14.0, 40)]),
    _station(8, "GEO_SensorCommunity 66535", "sensor_community", 52.3820, 4.9020,
             [("Noise level (LAeq)", "dB", 5.0, 3), ("Noise level minimum (LAmin)", "dB", 5.0, 3),
              ("Noise level maximum (LAmax)", "dB", 5.0, 3)]),
    _station(9, "GEO_SamenMeten GLB_12909873", "samen_meten", 52.354, 4.906, [(PM25, "ug/m3", 27.1, 8 * 24 * 60)]),
    _station(10, "GEO_KNMI Amsterdam-Noord", "knmi_weather", 52.3900, 4.9100, [("Air temperature", "Cel", 6.2, 10)]),
]

# A BRO groundwater well far from Zwolle (52.5168, 6.083): the nearest water level is
# more than 50 km away, as on production. BRO is the only source of "Groundwater level".
FAR_WELL = _station(20, "GEO_BRO B34D0012", "bro_groundwater", 52.0100, 5.3000,
                    [("Groundwater level", "m", 1.2, 600)])

# PM2.5 stations on a grid around Rotterdam: 121 within ~45 km, 25 of them within 10 km.
# The offline response sizes of q9 follow from this grid and OBS_INTERVAL_MIN, not from
# production: quote production sizes only from a live run (response_bytes in the report).
_ROTTERDAM = (51.9225, 4.47917)
ROTTERDAM_STATIONS = [
    _station(100 + i * 11 + j, f"SC R{i:02d}{j:02d}", "sensor_community",
             _ROTTERDAM[0] + (i - 5) * 0.04, _ROTTERDAM[1] + (j - 5) * 0.06, [(PM25, "ug/m3", 9.0 + i + j, 3)])
    for i in range(11) for j in range(11)
]

STATIONS = [*AMSTERDAM_STATIONS, FAR_WELL, *ROTTERDAM_STATIONS]
OBS_INTERVAL_MIN = 2.5  # Sensor.Community stations report about every 150 s


class EvalData:
    """The fake world, with switchable mutations for the metamorphic checks."""

    def __init__(self) -> None:
        snap = load_snapshot()
        self.measures: list[dict[str, Any]] = snap["measures"]
        self.costs: list[dict[str, Any]] = snap["costs"]
        self.profiles: dict[str, dict[str, float]] = snap["policy_profiles"]
        self._counter = itertools.count()
        self.capex_factor: dict[str, float] = {}
        self.score_delta: dict[tuple[str, str], float] = {}
        self.protected_area: str | None = None  # a whitelisted layer that applies at every site
        self.percentiles: dict[str, float] = {}  # indicator -> percentile, at every place

    def unordered(self, rows: list[Any]) -> list[Any]:
        """Rows in a different order on every request, as PostgREST may return them."""
        if len(rows) < 2:
            return list(rows)
        shift = next(self._counter) % len(rows) + 1
        return list(reversed(rows[shift:] + rows[:shift]))

    @contextmanager
    def mutated(self, spec: dict[str, Any] | None) -> Iterator[None]:
        """Apply one mutation for the duration: capex_factor or score_delta for a slug, a
        protected_area at the site, or percentiles of the place (indicator -> 0-100)."""
        if not spec:
            yield
            return
        self.protected_area, self.percentiles = spec.get("protected_area"), spec.get("percentiles") or {}
        slug = spec.get("slug", "")
        if "capex_factor" in spec:
            self.capex_factor[slug] = float(spec["capex_factor"])
        if "score_delta" in spec:
            self.score_delta[(slug, spec["goal"])] = float(spec["score_delta"])
        try:
            yield
        finally:
            self.protected_area, self.percentiles = None, {}
            self.capex_factor.pop(slug, None)
            self.score_delta.pop((slug, spec.get("goal", "")), None)

    def _scores(self, m: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"goal": g, "score": min(100, max(0, round(v + self.score_delta.get((m["slug"], g), 0)))),
                 "confidence": "computed", "updated_at": "2026-11-14T00:00:00+00:00"}
                for g, v in sorted(m["scores"].items())]

    def _costs(self, slug: str) -> list[dict[str, Any]]:
        factor = self.capex_factor.get(slug, 1.0)
        out = []
        for c in self.costs:
            if c["slug"] != slug:
                continue
            row = {k: v for k, v in c.items() if k != "slug"}
            if c["cost_type"] == "capex":
                row["value_typical"] = c["value_typical"] * factor
            row["updated_at"] = "2026-12-06T00:00:00+00:00"
            out.append(row)
        return out

    def measure_row(self, m: dict[str, Any], params: dict[str, str]) -> dict[str, Any]:
        row = {k: v for k, v in m.items() if k != "scores"}
        row.update({"id": measure_id(m["slug"]), "status": "active", "description": m["name"],
                    "data_completeness": 80.0 if m["scores"] else 20.0, "updated_at": "2026-12-01T00:00:00+00:00"})
        scores, costs = self._scores(m), self._costs(m["slug"])
        row["bgi_measure_scores"] = scores if "bgi_measure_scores.order" in params else self.unordered(scores)
        row["measure_costs"] = costs if "measure_costs.order" in params else self.unordered(costs)
        return row


def _eq(params: dict[str, str], key: str) -> str | None:
    v = params.get(key)
    return v[3:] if v and v.startswith("eq.") else None


# bgi_catalog.mcp_site_context_layers() as platform migration 071 whitelists them: no
# heritage layer (prod has no national layer of protected townscapes).
SITE_LAYERS = [
    {"constraint_code": "groundwater_protection", "constraint_label": "Groundwater protection area",
     "layer_coverage": "national", "source": "INSPIRE / Provincies (GWBG)",
     "share_computed_at": "2026-12-10T12:00:00+00:00"},
    {"constraint_code": "natura2000", "constraint_label": "Natura 2000 area", "layer_coverage": "national",
     "source": "PDOK (natura2000)", "share_computed_at": "2026-12-10T12:00:00+00:00"},
]


def _postgrest_or(tree: str, row: Mapping[str, Any]) -> bool:
    """PostgREST's or=(col.op.value,...) for the clauses the server sends: eq, like (* is the
    wildcard), is.null and not.like with a "quoted" value. A null (or missing) column matches
    only is.null, as in PostgREST: eq, like and not.like are all unknown on a null."""
    for clause in tree.strip("()").split(","):
        column, op, pattern = clause.split(".", 2)
        value = row.get(column)
        if op == "is" and pattern == "null":
            if value is None:
                return True
            continue
        negate = op == "not"
        if negate:
            op, pattern = pattern.split(".", 1)
        pattern = pattern.strip('"')
        if value is None:
            continue
        if op == "eq":
            hit = str(value) == pattern
        elif op == "like":
            hit = re.fullmatch(".*".join(map(re.escape, pattern.split("*"))), str(value), re.S) is not None
        else:
            raise AssertionError(f"the eval fake does not know the operator in {clause!r}")
        if hit != negate:
            return True
    return False


def _place_need(data: EvalData, args: Mapping[str, Any]) -> list[dict[str, Any]]:
    if args.get("p_gemeente_code"):
        gemeente = next(m for m in MUNICIPALITIES if m["cbs_code"] == args["p_gemeente_code"])
        rows = place_need_rows("gemeente", gemeente["cbs_code"], gemeente["name"], gemeente)
    else:
        if args.get("p_buurt_code"):
            buurt = next(b[2] for b in BUURTEN if b[2]["buurt_code"] == args["p_buurt_code"])
        else:
            buurt = min(BUURTEN, key=lambda b: _km(float(args["p_lat"]), float(args["p_lon"]), b[0], b[1]))[2]
        gemeente = next(m for m in MUNICIPALITIES if m["cbs_code"] == buurt["gemeente_code"])
        rows = place_need_rows("buurt", buurt["buurt_code"], buurt["buurt_name"], gemeente)
    return [{**r, "pct": data.percentiles[r["indicator"]]} if r["indicator"] in data.percentiles else r for r in rows]


def _keyword(params: dict[str, str]) -> str | None:
    tree = params.get("or")
    m = re.search(r'ilike\."\*(.*?)\*"', tree or "")
    return m.group(1).casefold() if m else None


def supabase_handler(data: EvalData) -> Callable[[httpx.Request], httpx.Response]:
    def handle(request: httpx.Request) -> httpx.Response:
        url = urlparse(str(request.url))
        path = url.path.split("/rest/v1/", 1)[-1]
        params = {k: v[0] for k, v in parse_qs(url.query).items()}

        if path.startswith("rpc/"):
            fn, args = path[4:], json.loads(request.content or b"{}")
            if fn == "mcp_find_municipalities":
                rows = MUNICIPALITIES
                if args.get("p_code"):
                    rows = [m for m in rows if m["cbs_code"] == str(args["p_code"]).upper()]
                if args.get("p_name"):
                    name = str(args["p_name"]).casefold()
                    rows = sorted((m for m in rows if name in m["name"].casefold()),
                                  key=lambda m: (m["name"].casefold() != name, m["name"]))
                if args.get("p_province"):
                    rows = [m for m in rows if str(args["p_province"]).casefold() in m["province"].casefold()]
                return httpx.Response(200, json=rows[: int(args.get("p_limit") or 20)])
            if fn == "mcp_context_at":
                lat, lon = float(args["p_lat"]), float(args["p_lon"])
                best = min(BUURTEN, key=lambda b: _km(lat, lon, b[0], b[1]))
                found = _km(lat, lon, best[0], best[1]) <= 2.0
                return httpx.Response(200, json=[{**best[2], "match": "contains"}] if found else [])
            if fn == "mcp_place_need":
                return httpx.Response(200, json=_place_need(data, args))
            if fn == "mcp_site_context_layers":
                return httpx.Response(200, json=SITE_LAYERS)
            if fn == "mcp_site_context":
                if args.get("p_buurt_code"):
                    # As 071 raises them: 22023 (HTTP 400) for a code it does not accept, P0002
                    # (HTTP 500) for a well-formed code that does not exist.
                    if not re.fullmatch(r"BU[0-9]{4}[0-9A-Z]{4}", str(args["p_buurt_code"])):
                        return httpx.Response(400, json={"code": "22023", "message": "not a CBS buurt code"})
                    match = [b[2] for b in BUURTEN if b[2]["buurt_code"] == args["p_buurt_code"]]
                    if not match:
                        return httpx.Response(500, json={"code": "P0002", "message": "buurt_code does not exist"})
                else:
                    lat, lon = float(args["p_lat"]), float(args["p_lon"])
                    best = min(BUURTEN, key=lambda b: _km(lat, lon, b[0], b[1]))
                    match = [best[2]] if _km(lat, lon, best[0], best[1]) <= 2.0 else []
                rows = []
                for b in match:
                    density, pct = SITE_FIGURES[b["buurt_code"]]
                    rows.append({"buurt_code": b["buurt_code"], "buurt_name": b["buurt_name"],
                                 "gemeente_code": b["gemeente_code"], "gemeente_name": b["gemeente_name"],
                                 "address_density": density, "address_density_pct": pct, "constraint_code": None,
                                 "constraint_label": None, "at_point": None, "buurt_share": None,
                                 "layer_coverage": None, "source": None})
                    if data.protected_area:
                        layer = next(x for x in SITE_LAYERS if x["constraint_code"] == data.protected_area)
                        rows.append({**rows[-1], **{k: layer[k] for k in ("constraint_code", "constraint_label",
                                                                          "layer_coverage", "source")},
                                     "at_point": True, "buurt_share": 0.5})
                return httpx.Response(200, json=rows)
            return httpx.Response(404, json={"code": "PGRST202", "message": f"no fake for rpc {fn}"})

        if path == "bgi_measures":
            rows = list(data.measures)
            if (slug := _eq(params, "slug")) is not None:
                rows = [m for m in rows if m["slug"] == slug]
            if (mid := _eq(params, "id")) is not None:
                rows = [m for m in rows if measure_id(m["slug"]) == mid]
            if (cat := _eq(params, "category")) is not None:
                rows = [m for m in rows if m["category"] == cat]
            if (kw := _keyword(params)) is not None:
                rows = [m for m in rows if kw in m["name"].casefold() or kw in (m["name_nl"] or "").casefold()]
            if "order" not in params:
                rows = data.unordered(rows)
            out = [data.measure_row(m, params) for m in rows]
            return httpx.Response(200, json=out[: int(params.get("limit", "100"))])

        mid = _eq(params, "measure_id")
        slug = next((m["slug"] for m in data.measures if measure_id(m["slug"]) == mid), None)
        if path == "measure_costs":
            rows = data._costs(slug) if slug else []
            return httpx.Response(200, json=rows if "order" in params else data.unordered(rows))
        if path == "measure_performance":
            rows = [{"id": str(uuid.uuid5(_NS, f"{slug}:{k}:{v}")), "parameter_key": k, "value_typical": v,
                     "value_min": lo, "value_max": hi, "confidence": conf,
                     "conditions": {"region": region} if region else None,
                     "evidence_id": str(uuid.uuid5(_NS, title)) if title else None,
                     "methodology": "measure_miner_llm_extraction" if mined else None,
                     "created_at": f"{day}T00:00:00+00:00", "updated_at": "2026-11-05T00:00:00+00:00",
                     "measure_evidence": {"title": title, "country": country} if title else None,
                     "parameter_units": {"unit_symbol": _UNITS[k][0], "display_name": _UNITS[k][1]}}
                    for k, v, lo, hi, conf, (region, country, title, day, mined) in PERFORMANCE.get(slug or "", [])]
            return httpx.Response(200, json=rows if "order" in params else data.unordered(rows))
        if path == "measure_constraints":
            rows = [{"measure_id": measure_id(slug), "constraint_type_code": code, "compatibility": compat,
                     "penalty_factor": 1.0, "explanation": why} for slug, code, compat, why in CONSTRAINTS]
            if slug is not None:
                rows = [r for r in rows if r["measure_id"] == mid]
            codes = params.get("constraint_type_code", "")
            if codes.startswith("in.("):
                rows = [r for r in rows if r["constraint_type_code"] in codes[4:-1].split(",")]
            return httpx.Response(200, json=rows if "order" in params else data.unordered(rows))
        if path in ("measure_co_benefits", "measure_site_requirements", "measure_evidence"):
            return httpx.Response(200, json=[])
        if path == "policy_profiles":
            name = _eq(params, "name")
            weights = data.profiles.get(name or "")
            if weights is None:
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[{"id": 1, "name": name, "policy_weights": [
                {"goal": g, "weight": w} for g, w in sorted(weights.items())]}])
        if path == "measure_policy_context":
            rows = list(POLICY_ROWS)
            if (code := _eq(params, "gemeente_code")) is not None:
                rows = [r for r in rows if r["gemeente_code"] == code]
            if (name := params.get("gemeente_name", "")).startswith("ilike."):
                needle = name[6:].strip("*").casefold()
                rows = [r for r in rows if needle in r["gemeente_name"].casefold()]
            if (slug_filter := _eq(params, "bgi_measures.slug")) is not None:
                rows = [r for r in rows if r["slug"] == slug_filter]
            # The issuer filter (and the expired read's rule-only filter) the server sends, applied
            # as PostgREST would, so a filter that matches nothing shows up instead of being hidden
            # by the server's own post-filter.
            if (tree := params.get("or")) is not None:
                rows = [r for r in rows if _postgrest_or(tree, r)]
            names = {m["slug"]: m["name"] for m in data.measures}
            out = [{**{k: v for k, v in r.items() if k != "slug"},
                    "bgi_measures": {"name": names[r["slug"]], "slug": r["slug"]}} for r in rows]
            if params.get("select") == "gemeente_code,gemeente_name":
                out = [{"gemeente_code": r["gemeente_code"], "gemeente_name": r["gemeente_name"]} for r in rows]
            return httpx.Response(200, json=out[: int(params.get("limit", "1000"))])
        return httpx.Response(404, json={"code": "PGRST205", "message": f"no fake for {path}"})

    return handle


# -- FROST ---------------------------------------------------------------------------


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * 6371.0088 * math.asin(min(1.0, math.sqrt(a)))


def _streams() -> list[tuple[int, dict[str, Any], tuple[str, str, float, int]]]:
    """(datastream id, station, stream) for every stream of every station."""
    return [(s["id"] * 10 + k, s, stream) for s in STATIONS for k, stream in enumerate(s["streams"])]


def _thing(station: dict[str, Any]) -> dict[str, Any]:
    return {"name": station["name"], "properties": {"source": station["source"]},
            "Locations": [{"location": {"type": "Point", "coordinates": [station["lon"], station["lat"]]}}]}


def _source_filter(flt: str) -> str | None:
    m = re.search(r"properties/source eq '([^']*)'", flt)
    return m.group(1) if m else None


def _latest_of_source(source: str, flt: str) -> httpx.Response:
    """Observations?$filter=Datastream/Thing/properties/source eq ... and phenomenonTime ge T: the newest, if any."""
    ages = [s[3] for _, st, s in _streams() if st["source"] == source]
    m = re.search(r"phenomenonTime ge (\S+)", flt)
    since = dt.datetime.fromisoformat(m.group(1).replace("Z", "+00:00")) if m else None
    if not ages:
        return httpx.Response(200, json={"value": []})
    newest = _now() - dt.timedelta(minutes=min(ages))
    hit = since is None or newest >= since
    return httpx.Response(200, json={"value": [{"phenomenonTime": _iso(newest)}] if hit else []})


def frost_handler(request: httpx.Request) -> httpx.Response:
    url = urlparse(str(request.url))
    path = url.path.rsplit("/", 1)[-1]
    params = {k: v[0] for k, v in parse_qs(url.query).items()}
    flt = unquote_plus(params.get("$filter", ""))
    expand = params.get("$expand", "")
    source = _source_filter(flt)
    if path == "Observations" and source is not None:
        return _latest_of_source(source, flt)
    if path == "Things" and source is not None:
        n = len({st["id"] for st in STATIONS if st["source"] == source})
        return httpx.Response(200, json={"value": [], "@iot.count": n})
    if path != "Datastreams":
        return httpx.Response(200, json={"value": []})

    rows = _streams()
    if source is not None:
        rows = [r for r in rows if r[1]["source"] == source]
    if (m := re.search(r"POINT\(([-\d.]+) ([-\d.]+)\)'\) lt ([\d.]+)", flt)):
        lon, lat, deg = float(m.group(1)), float(m.group(2)), float(m.group(3))
        # FROST compares plain degrees (see mcp_server/tools.py)
        rows = [r for r in rows if math.hypot(r[1]["lat"] - lat, r[1]["lon"] - lon) < deg]
    if (m := re.search(r"ObservedProperty/name eq '([^']*)'", flt)):
        rows = [r for r in rows if r[2][0] == m.group(1)]
    if (m := re.search(r"id in \(([\d,]+)\)", flt)):
        wanted = {int(x) for x in m.group(1).split(",")}
        rows = [r for r in rows if r[0] in wanted]

    if params.get("$count") == "true":
        # The tools only count with $top=0 (how many, not which).
        return httpx.Response(200, json={"value": [], "@iot.count": len(rows)})

    now = _now()
    window = re.search(r"phenomenonTime ge (\S+) and phenomenonTime le (\S+?);", expand)
    top_obs = re.search(r"Observations\(.*?\$top=(\d+)", expand)
    out = []
    for ds_id, station, (prop, unit, value, age_min) in rows[: int(params.get("$top", "1000"))]:
        row: dict[str, Any] = {"@iot.id": ds_id, "name": f"{station['name']} - {prop}",
                               "unitOfMeasurement": {"symbol": unit}, "ObservedProperty": {"name": prop},
                               "Thing": _thing(station)}
        if "Observations" in expand:
            latest = now - dt.timedelta(minutes=age_min)
            if window:
                start = dt.datetime.fromisoformat(window.group(1).replace("Z", "+00:00"))
                end = dt.datetime.fromisoformat(window.group(2).replace("Z", "+00:00"))
                span = (min(end, latest) - start).total_seconds() / 60
                available = max(0, int(span // OBS_INTERVAL_MIN) + 1)
                n = min(available, int(top_obs.group(1)) if top_obs else available)
                newest = min(end, latest)
                row["Observations"] = [
                    {"phenomenonTime": _iso(newest - dt.timedelta(minutes=OBS_INTERVAL_MIN * i)),
                     "result": round(value + (i % 7) * 0.3, 2)}
                    for i in range(n)
                ]
            else:
                row["Observations"] = [{"phenomenonTime": _iso(latest), "result": value}]
        out.append(row)
    return httpx.Response(200, json={"value": out})
