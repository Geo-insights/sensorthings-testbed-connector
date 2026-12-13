#!/usr/bin/env python
"""Push the KNMI weather or Luchtmeetnet readings FROST lacks for a time window.

Both connector sources read only the latest values (KNMI the last 10-minute slot,
Luchtmeetnet at most 24 hours back), so an outage longer than the retry queue can
hold leaves a hole: on 2026-12-12 01:00Z .. 12-13 00:00Z FROST's disk was full.
Both APIs still serve those hours; this script fills them.

Readings are made by the sources' own parsers and pushed by the connector's own
client, so they are labelled exactly as the connector labels them. Only readings
whose sensor_id::observed_property has a datastream on the primary FROST target and
whose time FROST does not hold there are pushed; nothing is registered.

  knmi          one EDR /area request per 10-minute slot in [--start, --end): the
                parser keeps the newest value per station, so a slot at a time.
  luchtmeetnet  one /measurements request (all its pages) per station with a
                datastream in FROST; its readings in [--start, --end).

Run it like scripts/catchup_samen_meten.py (see there: a throwaway container of the
connector image, the environment as docker compose resolves it, no data volume).

    python -u scripts/catchup_knmi_luchtmeetnet.py SOURCE --start ... --end ... \\
        [--stations ID,...] [--apply --record /out/record.csv]

--stations (KNMI WIGOS ids or Luchtmeetnet station numbers) is a canary. Dry run by
default. --apply records each batch before it is pushed and compares again after;
--revert --record FILE deletes what the record lists (dry run unless --apply).

Exit status: 0 done; 1 error, or requests that kept failing (the result is partial);
2 usage; 4 verification found pushed readings missing.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.catchup_samen_meten import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_VERIFY,
    Frost,
    _iso,
    _parse_time,
    append_record,
    misquoted_env,
    run_revert,
)

SLOT = timedelta(minutes=10)
PREFIX = {"knmi": "knmi-", "luchtmeetnet": "luchtmeetnet-"}
SOURCE_NAME = {"knmi": "knmi_weather", "luchtmeetnet": "luchtmeetnet"}


@dataclass
class Fetched:
    readings: list[Any] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def retrying(call: Callable[[], Any], *, attempts: int, pause: float) -> Any:
    """``call()``, again after ``pause`` seconds when it fails, ``attempts`` times in all."""
    for attempt in range(1, attempts + 1):
        try:
            return call()
        except Exception:
            if attempt == attempts:
                raise
            time.sleep(pause)
    raise RuntimeError("unreachable")


def slots(start: datetime, end: datetime) -> Iterator[datetime]:
    """Every 10-minute slot in [start, end)."""
    seconds = int(SLOT.total_seconds())
    first = -(-int(start.timestamp()) // seconds) * seconds
    when = datetime.fromtimestamp(first, UTC)
    while when < end:
        yield when
        when += SLOT


def knmi_area(when: datetime) -> Any:
    """The EDR /area answer for one slot, requested as the connector's KNMI source does."""
    import requests

    from app.config import settings
    from app.sources.knmi_weather import EDR_PARAMETER_NAMES

    base = settings.knmi_weather_api_url.rstrip("/").removesuffix("/locations")
    url = (f"{base}/area?coords=POLYGON((3.3 50.7,7.2 50.7,7.2 53.5,3.3 53.5,3.3 50.7))"
           f"&parameter-name={EDR_PARAMETER_NAMES}&datetime={_iso(when)}/{_iso(when)}")
    prepared = requests.Request("GET", url, headers={
        "User-Agent": "GeoInsights-Connector/1.0", "Authorization": settings.knmi_api_key or ""}).prepare()
    prepared.url = url  # KNMI wants the WKT unencoded
    with requests.Session() as session:
        resp = session.send(prepared, timeout=60)
    resp.raise_for_status()
    return resp.json()


def fetch_knmi(args: argparse.Namespace, sensor_ids: set[str], *, get: Callable[[datetime], Any] = knmi_area,
               progress: Callable[[str], None] = print) -> Fetched:
    from app.sources.knmi_weather import parse_edr_locations

    out = Fetched()
    todo = list(slots(args.start, args.end))
    for n, when in enumerate(todo, 1):
        try:
            data = retrying(partial(get, when), attempts=args.attempts, pause=args.retry_pause)
        except Exception as exc:
            out.failed.append(f"KNMI {_iso(when)}: {type(exc).__name__}")
            continue
        _stations, readings = parse_edr_locations(data if isinstance(data, dict) else {})
        # Another time than the slot asked for would be a misread answer.
        out.readings += [r for r in readings if r.timestamp == when and r.sensor_id in sensor_ids]
        if n % 24 == 0 or n == len(todo):
            progress(f"  KNMI {n}/{len(todo)} slots, {len(out.readings):,} readings, failed {len(out.failed)}")
        time.sleep(args.request_pause)
    return out


def luchtmeetnet_get(path: str, params: dict[str, str]) -> Any:
    import requests

    from app.config import settings

    resp = requests.get(f"{settings.luchtmeetnet_api_url.rstrip('/')}{path}", params=params, timeout=30,
                        headers={"Accept": "application/json", "User-Agent": "GeoInsights-Connector/1.0"})
    resp.raise_for_status()
    return resp.json()


def fetch_luchtmeetnet(args: argparse.Namespace, sensor_ids: set[str], *,
                       get: Callable[[str, dict[str, str]], Any] = luchtmeetnet_get,
                       progress: Callable[[str], None] = print) -> Fetched:
    from app.services.luchtmeetnet_source import _api_time, _last_page, _station_names_of
    from app.sources.luchtmeetnet import parse_measurements

    out = Fetched()

    def pages(path: str, params: dict[str, str]) -> Iterator[dict[str, Any]]:
        page, last = 1, 1
        while page <= last:
            query = {**params, "page": str(page)}
            data = retrying(partial(get, path, query), attempts=args.attempts, pause=args.retry_pause)
            time.sleep(args.request_pause)
            if not isinstance(data, dict) or not isinstance(data.get("data"), list):
                raise ValueError(f"{path} page {page} has no data list")
            last = _last_page(data) or 1
            yield data
            page += 1

    names: dict[str, str] = {}
    for data in pages("/stations", {}):  # without the names no reading can be labelled: let it fail
        names.update(_station_names_of(data))
    numbers = sorted(s.removeprefix(PREFIX["luchtmeetnet"]) for s in sensor_ids)
    for n, number in enumerate(numbers, 1):
        if number not in names:
            out.failed.append(f"Luchtmeetnet {number}: not in the station list")
            continue
        try:
            rows = [row for data in pages("/measurements", {
                "station_number": number, "start": _api_time(args.start), "end": _api_time(args.end)})
                for row in data["data"]]
        except Exception as exc:
            out.failed.append(f"Luchtmeetnet {number}: {type(exc).__name__}")
            continue
        # The parser gives a row without a time the current time: the window drops it.
        out.readings += [r for r in parse_measurements(rows, number, names[number])
                         if args.start <= r.timestamp < args.end]
        if n % 20 == 0 or n == len(numbers):
            progress(f"  Luchtmeetnet {n}/{len(numbers)} stations, {len(out.readings):,} readings, failed {len(out.failed)}")
    return out


FETCH: dict[str, Callable[..., Fetched]] = {"knmi": fetch_knmi, "luchtmeetnet": fetch_luchtmeetnet}


def missing_readings(readings: Sequence[Any], datastream_ids: dict[str, str],
                     frost_times: Callable[[str], set[datetime]], *, workers: int = 4,
                     ) -> tuple[list[tuple[str, Any]], Counter[str]]:
    """(FROST datastream, reading) for each time FROST lacks, oldest first; and the readings without a datastream."""
    by_ds: dict[str, dict[datetime, Any]] = {}
    unrouted: Counter[str] = Counter()
    for r in readings:
        ds = datastream_ids.get(f"{r.sensor_id}::{r.observed_property}")
        if ds is None:
            unrouted[r.observed_property] += 1
            continue
        by_ds.setdefault(str(ds), {}).setdefault(r.timestamp.astimezone(UTC), r)
    with ThreadPoolExecutor(workers) as pool:
        held = dict(zip(by_ds, pool.map(frost_times, by_ds), strict=True))
    out = [(ds, r) for ds, rows in by_ds.items() for when, r in rows.items() if when not in held[ds]]
    return sorted(out, key=lambda pair: pair[1].timestamp), unrouted


def catch_up(args: argparse.Namespace, *, client: Any, frost: Any, fetch: Callable[..., Fetched]) -> int:
    datastream_ids = dict(client._datastream_ids.snapshot())
    sensor_ids = {key.split("::")[0] for key in datastream_ids if "::" in key and key.startswith(PREFIX[args.source])}
    if args.stations:
        sensor_ids &= {PREFIX[args.source] + s for s in args.stations}
    if not sensor_ids:
        print("No sensor with a datastream in FROST matches.", file=sys.stderr)
        return EXIT_ERROR
    print(f"{args.source}: {len(sensor_ids):,} sensors with a datastream, {_iso(args.start)} to {_iso(args.end)}")
    fetched = fetch(args, sensor_ids)

    def compare() -> tuple[list[tuple[str, Any]], Counter[str]]:
        return missing_readings(fetched.readings, datastream_ids, lambda ds: frost.times(ds, args.start, args.end))

    missing, unrouted = compare()
    print(f"{len(fetched.readings):,} readings from the source, {len(missing):,} missing in FROST in "
          f"{len({ds for ds, _ in missing}):,} datastreams; {sum(unrouted.values()):,} without a datastream "
          f"{dict(unrouted.most_common())}; failed requests {len(fetched.failed):,}")
    for line in fetched.failed[:10]:
        print(f"  failed: {line}")
    if missing:
        hours = Counter(f"{r.timestamp.astimezone(UTC):%m-%d %H}h" for _, r in missing)
        print("  per hour: " + ", ".join(f"{h} {n:,}" for h, n in sorted(hours.items())))
    partial = EXIT_ERROR if fetched.failed else EXIT_OK
    if not args.apply:
        print("Dry run: nothing was written. Re-run with --apply --record FILE to push.")
        return partial
    pushed = 0
    for i in range(0, len(missing), args.batch):
        batch = missing[i : i + args.batch]
        append_record(args.record, [(ds, r.timestamp) for ds, r in batch])
        result = client.push_observations([r for _, r in batch], source=SOURCE_NAME[args.source])
        pushed += int(result.get("total_sent", 0) or 0)
        print(f"  pushed {pushed:,}/{len(missing):,}")
    again, _ = compare()
    if again:
        print(f"Verification: {len(again):,} readings still missing.")
        return EXIT_VERIFY
    print(f"Verification: nothing missing any more; pushed {pushed:,}.")
    return partial


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Push the KNMI or Luchtmeetnet readings FROST lacks for a window.")
    parser.add_argument("source", choices=sorted(FETCH))
    parser.add_argument("--start", type=_parse_time, required=True)
    parser.add_argument("--end", type=_parse_time, required=True, help="exclusive")
    parser.add_argument("--stations", type=lambda s: [x.strip() for x in s.split(",") if x.strip()], metavar="ID,...")
    parser.add_argument("--apply", action="store_true", help="push (default: dry run)")
    parser.add_argument("--record", type=Path, metavar="FILE", help="with --apply / --revert: the (datastream, time) record")
    parser.add_argument("--revert", action="store_true", help="delete the observations of --record (dry run unless --apply)")
    parser.add_argument("--batch", type=int, default=2000, help="readings per push (%(default)s)")
    parser.add_argument("--attempts", type=int, default=4, help="tries per request (%(default)s)")
    parser.add_argument("--retry-pause", type=float, default=60, help="seconds before a failed request again (%(default)s)")
    parser.add_argument("--request-pause", type=float, default=1, help="seconds between requests (%(default)s)")
    args = parser.parse_args(argv)
    if args.start >= args.end:
        parser.error("--start must be before --end")
    if args.end > datetime.now(UTC):
        parser.error("--end must lie in the past: the connector itself writes the present")
    if (args.apply or args.revert) and args.record is None:
        parser.error("--apply and --revert need --record FILE")
    if args.revert and not args.record.is_file():
        parser.error("--revert needs an existing --record FILE")
    return args


def main(argv: Sequence[str] | None = None, *, client: Any = None, frost: Any = None,
         fetch: Callable[..., Fetched] | None = None) -> int:
    args = parse_args(argv)
    quoted = misquoted_env()
    if quoted:
        print(f"Refusing to start: {', '.join(quoted)} still carry an env file's quotes. Pass the environment as "
              "docker compose resolves it (see scripts/catchup_samen_meten.py).", file=sys.stderr)
        return EXIT_ERROR
    if client is None:
        from app.services.sensorthings_client import client as connector_client

        client = connector_client
    frost = frost or Frost(client)
    if args.revert:
        return run_revert(args, frost)
    print(f"Catch-up ({'APPLY: pushes the missing readings' if args.apply else 'DRY RUN: nothing is written'})")
    client.warm_datastream_cache()
    return catch_up(args, client=client, frost=frost, fetch=fetch or FETCH[args.source])


if __name__ == "__main__":
    sys.exit(main())
