#!/usr/bin/env python
"""Push the Samen Meten observations FROST lacks for a time window (follow-up of #47).

Until 9c0c797 a Samen Meten datastream without a fetched timestamp read only the
hour before the cycle's start, so every restart lost the hours RIVM published
late; on 2026-11-24..27 FROST lacked about half the hours RIVM has. #47 stops new
gaps; this script fills old ones.

Per RIVM Datastream the connector reads (the source's own discovery and
mapping, app.services.samen_meten_source), whose sensor_id::observed_property
has a datastream on the primary FROST target: the RIVM observations in
[--start, --end) whose phenomenonTime FROST does not hold in that datastream,
turned into readings by the source's own parse_observations and pushed by the
connector's own client (push_observations), so they are labelled exactly as the
connector labels them. --only-datastreams FILE (FROST datastream ids, one per
line) limits the run, e.g. to datastreams with data in the last weeks;
--things ID,... (RIVM Thing ids) is a canary.

Run it in a throwaway container of the connector image with the connector's
environment but NOT its data volume: the client keeps its entity cache and
dead-letter file under data/, and those belong to the running connector.

Pass the environment as docker compose resolves it, not connector.env itself:
``docker run --env-file`` keeps the quotes around a value such as
SENSORTHINGS_BASE_URLS='[...]' (compose strips them). The client then splits the
JSON at its commas into bogus targets and logs their names, password included
(2026-11-28). The script refuses to start on a quoted SENSORTHINGS_* value.

    cd /opt/geo-insights && install -m 600 /dev/null /root/catchup.env && \\
        docker compose config --format json | python3 -c 'import json, sys
    env = json.load(sys.stdin)["services"]["connector"]["environment"]
    for k, v in env.items():  # an env file holds one line per value; JSON may span lines
        if "\\n" in v:
            assert json.loads(v) == json.loads(v.replace("\\n", " ")), k
            env[k] = v.replace("\\n", " ")
    sys.stdout.write("".join(f"{k}={v}\\n" for k, v in env.items()))' > /root/catchup.env
    docker run --rm --env-file /root/catchup.env -v /tmp/catchup:/out <connector image> \\
        python -u scripts/catchup_samen_meten.py --only-datastreams /out/ds.txt [--things 12507] \\
        [--apply --record /out/record.csv]
    rm /root/catchup.env

Safety
------
* Dry run by default: reads RIVM and FROST, writes nothing.
* --apply needs --record FILE: each batch's (datastream id, phenomenonTime) pairs
  are appended and fsync'ed before the batch is pushed.
* After --apply the same datastreams are compared again; exit 4 when hours that
  were pushed are still missing.
* --revert --record FILE deletes, per recorded pair, the observations at that
  time in that datastream (dry run unless --apply). The window lay in the past,
  so the connector writes nothing there itself; check with the dry run first.

Exit status: 0 done; 1 error; 2 usage; 4 verification found pushed hours missing.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import os
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

EXIT_OK, EXIT_ERROR, EXIT_VERIFY = 0, 1, 4
RECORD_HEADER = ["datastream_id", "phenomenon_time"]


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _start_time(value: Any) -> datetime:
    """The start of a phenomenonTime: an instant, an "a/b" interval, or (STA v2.0) {"start": ..., "end": ...}."""
    if isinstance(value, dict):
        value = value.get("start")
    return _parse_time(str(value).split("/")[0])


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Target:
    """One RIVM Datastream and the FROST datastream its readings go to."""

    thing_id: int
    thing_name: str
    rivm_ds: int
    observed_property: str
    frost_ds: str


@dataclass
class Outcome:
    compared: int = 0
    rivm_hours: int = 0
    missing: int = 0
    pushed: int = 0
    failed: list[str] = field(default_factory=list)
    failure_kinds: Counter[str] = field(default_factory=Counter)


def missing_observations(rivm: Iterable[dict[str, Any]], frost_times: set[datetime]) -> list[dict[str, Any]]:
    """The RIVM observations whose phenomenonTime FROST does not hold, each time once."""
    out, seen = [], set()
    for obs in rivm:
        raw = obs.get("phenomenonTime")
        if not raw or obs.get("result") is None:
            continue
        when = _start_time(raw)
        if when in frost_times or when in seen:
            continue
        seen.add(when)
        out.append(obs)
    return out


def targets_of(things: dict[int, dict[str, Any]], datastream_ids: dict[str, str], *,
               only_frost: set[str] | None, only_things: set[int] | None) -> list[Target]:
    """The RIVM Datastreams with a FROST datastream, as the connector routes them."""
    from app.sources.samen_meten import samen_meten_sensor_id

    out = []
    for thing_id, meta in sorted(things.items()):
        if only_things and thing_id not in only_things:
            continue
        for ds in meta.get("datastreams", []):
            frost = datastream_ids.get(f"{samen_meten_sensor_id(thing_id)}::{ds['observed_property']}")
            if frost is None or (only_frost is not None and str(frost) not in only_frost):
                continue
            out.append(Target(thing_id, meta["name"], int(ds["ds_id"]), ds["observed_property"], str(frost)))
    return out


def append_record(path: Path, pairs: Iterable[tuple[str, datetime]]) -> None:
    new = not path.exists() or not path.stat().st_size
    with path.open("a", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        if new:
            writer.writerow(RECORD_HEADER)
        writer.writerows((ds, _iso(t)) for ds, t in pairs)
        f.flush()
        os.fsync(f.fileno())


def read_record(path: Path) -> list[tuple[str, datetime]]:
    with path.open(encoding="utf-8", newline="") as f:
        reader = csv.reader(f)
        if next(reader, []) != RECORD_HEADER:
            raise ValueError(f"{path} is not a record of this script")
        return sorted({(row[0], _parse_time(row[1])) for row in reader if len(row) == 2})


class Frost:
    """Reads (and on --revert deletes) observations on the primary FROST target with the connector's credentials."""

    def __init__(self, client: Any) -> None:
        import requests

        self._requests = requests
        self.base = client._primary_base_url().rstrip("/")
        self.headers = client._headers_for_url(self.base)

    def times(self, ds: str, start: datetime, end: datetime) -> set[datetime]:
        flt = f"phenomenonTime ge {_iso(start)} and phenomenonTime lt {_iso(end)}"
        url, params = f"{self.base}/Datastreams({ds})/Observations", {"$filter": flt, "$select": "phenomenonTime", "$top": "1000"}
        out: set[datetime] = set()
        while url:
            resp = self._requests.get(url, params=params, headers=self.headers, timeout=60)
            resp.raise_for_status()
            data = resp.json()
            out |= {_start_time(o["phenomenonTime"]) for o in data.get("value", [])}
            url, params = data.get("@iot.nextLink") or data.get("@nextLink"), None
        return out

    def ids_at(self, ds: str, when: datetime) -> list[Any]:
        resp = self._requests.get(f"{self.base}/Datastreams({ds})/Observations",
                                  params={"$filter": f"phenomenonTime eq {_iso(when)}"}, headers=self.headers, timeout=60)
        resp.raise_for_status()
        return [o.get("@iot.id", o.get("id")) for o in resp.json().get("value", [])]

    def delete(self, obs_id: Any) -> None:
        resp = self._requests.delete(f"{self.base}/Observations({obs_id})", headers=self.headers, timeout=60)
        resp.raise_for_status()


THINGS_PATH = "/Things?$expand=Locations,Datastreams($expand=ObservedProperty)&$top=100"


async def discover_all(source: Any, *, base_url: str, attempts: int = 5, pause: float = 60,
                       progress: Callable[[str], None] = print) -> None:
    """Every RIVM Thing into ``source._discovered_things``, as the source's own discovery stores them.

    The source's _discover_things stops at the first page that fails all its
    retries, and keeps what it has; the full run of 2026-11-28 got the Things of 17
    pages and compared 1,442 of 3,815 datastreams. A catch-up needs them all: a
    failed page is tried again after a pause, up to ``attempts`` times, and then the
    run stops instead of going on with part of the Things.
    """
    from app.sources.samen_meten import parse_things_response

    next_path: str | None = THINGS_PATH
    pages = 0
    while next_path:
        for attempt in range(1, attempts + 1):
            try:
                data = await source._client.get(next_path)
                break
            except Exception as exc:
                if attempt == attempts:
                    raise RuntimeError(f"RIVM Things page failed {attempts} times: {next_path}") from exc
                progress(f"  Things page failed ({type(exc).__name__}); again in {pause}s: {next_path}")
                await asyncio.sleep(pause)
        if not isinstance(data, dict):
            raise RuntimeError(f"RIVM Things page is not a JSON object: {next_path}")
        for thing in parse_things_response(data):
            source._discovered_things[thing["thing_id"]] = {
                key: thing[key] for key in ("name", "lat", "lon", "datastreams")}
        pages += 1
        link = data.get("@iot.nextLink")
        next_path = (str(link)[len(base_url):] if str(link).startswith(base_url) else str(link)) if link else None
    progress(f"{len(source._discovered_things):,} RIVM Things discovered ({pages} pages)")


async def catch_up(args: argparse.Namespace, *, source: Any, client: Any, frost: Any,
                   progress: Callable[[str], None] = print) -> Outcome:
    from app.config import settings
    from app.sources.samen_meten import parse_observations, samen_meten_sensor_id

    if not source._discovered_things:
        await discover_all(source, base_url=settings.samen_meten_api_url, pause=args.retry_pause, progress=progress)
    datastream_ids = dict(client._datastream_ids.snapshot())
    only = set(Path(args.only_datastreams).read_text(encoding="utf-8").split()) if args.only_datastreams else None
    targets = targets_of(source._discovered_things, datastream_ids, only_frost=only, only_things=set(args.things or ()))
    progress(f"{len(targets):,} RIVM datastreams with a FROST datastream to compare, {_iso(args.start)} to {_iso(args.end)}")
    outcome = Outcome()
    sem = asyncio.Semaphore(args.concurrency)
    pending: list[Any] = []

    async def compare(t: Target) -> tuple[str, str] | None:
        """Compare one target; on failure (kind, message), else None."""
        side = "RIVM"
        try:
            async with sem:
                data = await source._client.get(f"/Datastreams({t.rivm_ds})/Observations", params={
                    "$filter": f"phenomenonTime ge {_iso(args.start)} and phenomenonTime lt {_iso(args.end)}",
                    "$orderby": "phenomenonTime asc", "$top": "1000"})
            rivm = data.get("value", []) if isinstance(data, dict) else []
            side = "FROST"
            frost_times = await asyncio.to_thread(frost.times, t.frost_ds, args.start, args.end)
        except Exception as exc:
            # Timeouts often carry no message: the side and the exception type say what failed.
            kind = f"{side} {type(exc).__name__}"
            return kind, f"{t.thing_name} {t.observed_property}: {kind}: {exc}"
        missing = missing_observations(rivm, frost_times)
        outcome.compared += 1
        outcome.rivm_hours += len(rivm)
        outcome.missing += len(missing)
        if missing:
            readings = parse_observations(observations=missing, sensor_id=samen_meten_sensor_id(t.thing_id),
                                          sensor_name=f"SamenMeten {t.thing_name} sensor",
                                          observed_property=t.observed_property, thing_name=f"SamenMeten {t.thing_name}")
            pending.extend((t.frost_ds, r) for r in readings)
        return None

    async def sweep(todo: list[Target], label: str) -> list[tuple[Target, tuple[str, str]]]:
        failures: list[tuple[Target, tuple[str, str]]] = []
        for start in range(0, len(todo), 200):
            chunk = todo[start : start + 200]
            results = await asyncio.gather(*(compare(t) for t in chunk))
            failures += [(t, r) for t, r in zip(chunk, results, strict=True) if r is not None]
            if args.apply:
                while len(pending) >= args.batch:
                    await asyncio.to_thread(_push, client, args.record, pending[: args.batch], outcome)
                    del pending[: args.batch]
            progress(f"  {label}compared {min(start + 200, len(todo)):,}/{len(todo):,}; missing {outcome.missing:,}; "
                     f"pushed {outcome.pushed:,}; failed {len(failures):,}")
        return failures

    failures = await sweep(targets, "")
    # RIVM times out now and then: compare the failed targets again, after a pause.
    for attempt in range(2, args.passes + 1):
        if not failures:
            break
        progress(f"Comparing the {len(failures):,} failed again in {args.retry_pause}s (pass {attempt} of {args.passes})")
        await asyncio.sleep(args.retry_pause)
        failures = await sweep([t for t, _ in failures], f"pass {attempt}: ")
    outcome.failed = [message for _, (_, message) in failures]
    outcome.failure_kinds = Counter(kind for _, (kind, _) in failures)
    if args.apply and pending:
        await asyncio.to_thread(_push, client, args.record, pending, outcome)
    return outcome


def _push(client: Any, record: Path, batch: Sequence[tuple[str, Any]], outcome: Outcome) -> None:
    append_record(record, [(ds, r.timestamp) for ds, r in batch])
    result = client.push_observations([r for _, r in batch], source="samen_meten")
    outcome.pushed += int(result.get("total_sent", 0) or 0)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Push the Samen Meten observations FROST lacks for a window.")
    parser.add_argument("--start", type=_parse_time, default=_parse_time("2026-11-24T00:00:00Z"))
    parser.add_argument("--end", type=_parse_time, default=_parse_time("2026-11-27T12:00:00Z"))
    parser.add_argument("--only-datastreams", metavar="FILE", help="FROST datastream ids to consider, one per line")
    parser.add_argument("--things", type=lambda s: [int(x) for x in s.split(",") if x.strip()],
                        metavar="ID,...", help="RIVM Thing ids only (canary)")
    parser.add_argument("--apply", action="store_true", help="push (default: dry run)")
    parser.add_argument("--record", type=Path, metavar="FILE", help="with --apply / --revert: the (datastream, time) record")
    parser.add_argument("--revert", action="store_true", help="delete the observations of --record (dry run unless --apply)")
    parser.add_argument("--concurrency", type=int, default=4, help="RIVM requests at once (%(default)s)")
    parser.add_argument("--batch", type=int, default=2000, help="readings per push (%(default)s)")
    parser.add_argument("--passes", type=int, default=3, help="compare failed targets again, up to this many passes (%(default)s)")
    parser.add_argument("--retry-pause", type=int, default=60, help="seconds before each further pass (%(default)s)")
    args = parser.parse_args(argv)
    if args.start >= args.end:
        parser.error("--start must be before --end")
    if (args.apply or args.revert) and args.record is None:
        parser.error("--apply and --revert need --record FILE")
    if args.revert and not args.record.is_file():
        parser.error("--revert needs an existing --record FILE")
    return args


def run_revert(args: argparse.Namespace, frost: Any) -> int:
    pairs = read_record(args.record)
    print(f"Revert {len(pairs):,} recorded (datastream, time) pairs ({'APPLY' if args.apply else 'DRY RUN'})")
    found = deleted = 0
    for ds, when in pairs:
        for obs_id in frost.ids_at(ds, when):
            found += 1
            if args.apply:
                frost.delete(obs_id)
                deleted += 1
    print(f"Observations at those times: {found:,}; deleted: {deleted:,}")
    return EXIT_OK


def misquoted_env(environ: dict[str, str] | None = None) -> list[str]:
    """The SENSORTHINGS_* variables whose value still carries an env file's quotes (names only, never values)."""
    env = os.environ if environ is None else environ
    return sorted(k for k, v in env.items()
                  if k.startswith("SENSORTHINGS_") and len(v) >= 2 and v[0] in "'\"" and v[-1] == v[0])


def main(argv: Sequence[str] | None = None, *, source: Any = None, client: Any = None, frost: Any = None) -> int:
    args = parse_args(argv)
    quoted = misquoted_env()
    if quoted:
        print(f"Refusing to start: {', '.join(quoted)} still carry an env file's quotes, so the connector would "
              "misread them. Pass the environment as docker compose resolves it (see the module docstring).",
              file=sys.stderr)
        return EXIT_ERROR
    if client is None:
        from app.services.sensorthings_client import client as connector_client

        client = connector_client
    if frost is None:
        frost = Frost(client)
    if args.revert:
        return run_revert(args, frost)
    if source is None:
        from app.services.samen_meten_source import SamenMetenPollingSource

        source = SamenMetenPollingSource()
    print(f"Samen Meten catch-up ({'APPLY: pushes the missing observations' if args.apply else 'DRY RUN: nothing is written'})")
    client.warm_datastream_cache()
    outcome = asyncio.run(catch_up(args, source=source, client=client, frost=frost))
    print(f"Compared {outcome.compared:,} datastreams: RIVM observations {outcome.rivm_hours:,}, missing in FROST "
          f"{outcome.missing:,}; pushed {outcome.pushed:,}; failed comparisons {len(outcome.failed):,}")
    for kind, count in outcome.failure_kinds.most_common():
        print(f"  failed {count:,}: {kind}")
    for line in outcome.failed[:10]:
        print(f"  failed: {line}")
    if not args.apply:
        print("Dry run: nothing was written. Re-run with --apply --record FILE to push.")
        return EXIT_OK
    args.apply = False
    again = asyncio.run(catch_up(args, source=source, client=client, frost=frost, progress=lambda _m: None))
    if again.missing:
        print(f"Verification: {again.missing:,} observations still missing (pushes that failed, or RIVM added more).")
        return EXIT_VERIFY
    print("Verification: nothing missing any more in the compared datastreams.")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
