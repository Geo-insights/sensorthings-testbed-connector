"""Build the SQL that loads CBS 2024 buurt indicators into geo_context.buurt_indicators.

Issue #51 item 3: buurt_indicators held 16 of the 14,574 buurten, because the MVP backend
filled it per area of interest, on request. These files fill every buurt, for the MCP
server's get_context_summary.

Source (CBS open data, CC BY 4.0): 85984NED "Kerncijfers wijken en buurten 2024", on the
2024 buurt division, which is the one in geo_context.neighborhoods (14,574 buurten; the
2025 tables have 14,729). Average income per inhabitant is in that table for only 1,950
buurten (CBS publishes it later); for the rest it comes from 85618NED (2023) when the buurt
code exists there, and the row's source says so.

Not loaded, because CBS has no values: the distances to green, park, forest, sport and
water. The proximity tables (86134NED for 2024, and every edition back to 2020) leave them
empty, for every buurt checked. dist_green_km and friends need another source.

Units follow the MVP loader (Geo-Insights-MVP backend/services/cbs_odata.py), because
geo_context.compute_location_multipliers divides by them: woz_value in euro (CBS gives
x 1000 euro), avg_income in 1000 euro per inhabitant, densities per km2.

Writes deploy/supabase/data/cbs_buurt_indicators_2024_<n>.sql, parts small enough for the
Supabase SQL editor. Each part is one transaction and can run twice.

Usage:
    python scripts/build_cbs_buurt_indicators_sql.py [--rows-per-file 4000]
"""

from __future__ import annotations

import argparse
import datetime
import math
from pathlib import Path
from typing import Any

import requests

V3 = "https://opendata.cbs.nl/ODataApi/odata"
FEED = "https://opendata.cbs.nl/ODataFeed/odata"
HEADERS = {"User-Agent": "geo-context-backfill"}
OUT_DIR = Path(__file__).resolve().parents[1] / "deploy" / "supabase" / "data"
SOURCE = "CBS 85984NED (2024)"
SOURCE_INCOME_2023 = "CBS 85984NED (2024); avg_income 85618NED (2023)"
EXPECTED_BUURTEN = 14574  # geo_context.neighborhoods on prod, 2026-12-07

# CBS column title -> (our column, factor). Looked up by title, because the numeric
# suffix of a CBS key differs between editions.
KERNCIJFERS = {
    "Gemiddelde WOZ-waarde van woningen": ("woz_value", 1000.0),
    "Gemiddeld inkomen per inwoner": ("avg_income", 1.0),
    "Bevolkingsdichtheid": ("population_density", 1.0),
    "Omgevingsadressendichtheid": ("address_density", 1.0),
}
INCOME_2023 = {"Gemiddeld inkomen per inwoner": ("avg_income", 1.0)}
COLUMNS = [
    "buurtcode", "buurtnaam", "wijkcode", "gemeentecode",
    "woz_value", "avg_income", "population_density", "address_density", "source",
]


def _get(session: requests.Session, url: str, params: dict[str, str] | None = None) -> list[dict[str, Any]]:
    resp = session.get(url, params=params, timeout=120)
    resp.raise_for_status()
    value: list[dict[str, Any]] = resp.json()["value"]
    return value


def _keys_by_title(session: requests.Session, table: str, wanted: dict[str, tuple[str, float]]) -> dict[str, tuple[str, float]]:
    """CBS key -> (our column, factor), for the titles in *wanted*; every title must exist."""
    found: dict[str, tuple[str, float]] = {}
    titles: set[str] = set()
    for prop in _get(session, f"{V3}/{table}/DataProperties"):
        title = (prop.get("Title") or "").strip()
        if prop.get("Type") == "Topic" and title in wanted:
            found[prop["Key"]] = wanted[title]
            titles.add(title)
    if missing := sorted(set(wanted) - titles):
        raise SystemExit(f"{table}: no column titled {missing}")
    return found


def _buurt_rows(session: requests.Session, table: str, keys: list[str]) -> dict[str, dict[str, Any]]:
    """Rows of *table* for every buurt (code BU...), keyed by buurt code.

    The ODataApi returns at most 10,000 rows and cannot skip; the ODataFeed endpoint pages
    through odata.nextLink.
    """
    rows: dict[str, dict[str, Any]] = {}
    url: str | None = f"{FEED}/{table}/TypedDataSet"
    params: dict[str, str] | None = {
        "$filter": "startswith(WijkenEnBuurten,'BU')",
        "$select": ",".join(["WijkenEnBuurten", *keys]),
        "$format": "json",
    }
    while url:
        resp = session.get(url, params=params, timeout=120)
        resp.raise_for_status()
        body = resp.json()
        for row in body["value"]:
            rows[row["WijkenEnBuurten"].strip()] = row
        url, params = body.get("odata.nextLink"), None  # the link carries the query
        if url and not url.startswith(FEED + "/"):
            raise SystemExit(f"unexpected next link: {url[:80]}")
    return rows


def _sql(value: Any) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return "NULL"
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    return repr(round(float(value), 4))


def build(rows_per_file: int) -> list[Path]:
    session = requests.Session()
    session.headers.update(HEADERS)
    kern_keys = _keys_by_title(session, "85984NED", KERNCIJFERS)
    income_keys = _keys_by_title(session, "85618NED", INCOME_2023)
    names = {d["Key"].strip(): d["Title"].strip() for d in _get(
        session, f"{V3}/85984NED/WijkenEnBuurten",
        {"$filter": "startswith(Key,'BU')", "$select": "Key,Title"})}
    kern = _buurt_rows(session, "85984NED", list(kern_keys))
    income_2023 = _buurt_rows(session, "85618NED", list(income_keys))
    if not (len(names) == len(kern) == EXPECTED_BUURTEN):
        raise SystemExit(f"expected {EXPECTED_BUURTEN} buurten, got names={len(names)} kerncijfers={len(kern)}")

    records: list[dict[str, Any]] = []
    for code in sorted(names):
        rec: dict[str, Any] = {
            "buurtcode": code, "buurtnaam": names[code],
            "wijkcode": "WK" + code[2:8], "gemeentecode": "GM" + code[2:6], "source": SOURCE,
        }
        for key, (column, factor) in kern_keys.items():
            raw = kern[code].get(key)
            rec[column] = None if raw is None else float(raw) * factor
        if rec["avg_income"] is None:
            (key_2023,) = income_keys
            raw = income_2023.get(code, {}).get(key_2023)
            if raw is not None:
                rec["avg_income"], rec["source"] = float(raw), SOURCE_INCOME_2023
        records.append(rec)

    today = datetime.date.today().isoformat()
    parts = [records[i:i + rows_per_file] for i in range(0, len(records), rows_per_file)]
    for old in OUT_DIR.glob("cbs_buurt_indicators_2024_*.sql"):
        old.unlink()
    written = []
    updates = ",\n  ".join(f"{c} = EXCLUDED.{c}" for c in COLUMNS[1:])
    for n, part in enumerate(parts, start=1):
        values = ",\n".join("  (" + ", ".join(_sql(r[c]) for c in COLUMNS) + ")" for r in part)
        first = records.index(part[0]) + 1
        path = OUT_DIR / f"cbs_buurt_indicators_2024_{n}.sql"
        path.write_text(f"""-- CBS buurt indicators 2024, part {n} of {len(parts)} (buurten {first}-{first + len(part) - 1} of {len(records)}),
-- for geo_context.buurt_indicators (issue #51 item 3).
--
-- Generated by scripts/build_cbs_buurt_indicators_sql.py on {today}; do not edit by hand.
-- Source: {SOURCE}, CBS open data, CC BY 4.0. Units and columns: see the script.
--
-- Run every part, in any order. Each is one transaction and can run twice: a buurt's row
-- is created or its CBS key figures are overwritten. Distance, health and Leefbaarometer
-- columns are not touched.

BEGIN;

INSERT INTO geo_context.buurt_indicators ({", ".join(COLUMNS)}) VALUES
{values}
ON CONFLICT (buurtcode) DO UPDATE SET
  {updates},
  fetched_at = now();

COMMIT;

-- Check (one result): buurten loaded from CBS 2024 so far (after all parts: {len(records)}),
-- how many are a buurt in geo_context.neighborhoods (expect the same number), and how many
-- have a WOZ value and an income (after all parts: {sum(1 for r in records if r["woz_value"] is not None)} and {sum(1 for r in records if r["avg_income"] is not None)}).
SELECT count(*) AS cbs_2024_rows, count(n.cbs_code) AS matching_neighborhoods,
       count(bi.woz_value) AS with_woz, count(bi.avg_income) AS with_income
FROM geo_context.buurt_indicators AS bi
LEFT JOIN geo_context.neighborhoods AS n ON n.cbs_code = bi.buurtcode
WHERE bi.source LIKE 'CBS 85984NED (2024)%';
""", encoding="utf-8")
        written.append(path)
    filled = {c: sum(1 for r in records if r[c] is not None) for c in COLUMNS[4:-1]}
    from_2023 = sum(1 for r in records if r["source"] == SOURCE_INCOME_2023)
    print(f"{len(records)} buurten in {len(parts)} files; values per column: {filled}; income from 2023: {from_2023}")
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rows-per-file", type=int, default=4000)
    for path in build(parser.parse_args().rows_per_file):
        print(path.relative_to(OUT_DIR.parents[2]), f"{path.stat().st_size / 1e6:.2f} MB")


if __name__ == "__main__":
    main()
