#!/usr/bin/env python3
"""Checks this server and reports to its Healthchecks.io check, which emails when it fails or falls silent.

    server_health.py frost|connector [--dry-run]

Run every 15 minutes from cron (deploy/README.md, "Warnings"). The ping URL is read from
/etc/server-health.url (mode 600) and is never printed: whoever has it can report this server healthy.
A problem is reported only when it is still there two minutes later, so a redeploy does not send mail.
What is sent: the text of the problems, e.g. "disk: 5.2 GB free (limit 6)".
Standard library only: it runs on the host, outside the containers.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

URL_FILE = Path("/etc/server-health.url")
STATE_FILE = Path("/var/lib/server-health.last-id")
RECHECK_SECONDS = 120

# FROST server: 150 GB disk since the CPX32 rescale (2026-12-23). At the measured 0.235 GB a day
# 20 GB is about three months' notice, and still about eight days at the 2.4 GB a day of the
# 2026-12-12 outage.
MIN_FREE_GB = {"frost": 20.0, "connector": 4.0}
CONTAINERS = {
    "frost": ("frost-frost-db-1", "frost-frost-server-1", "frost-mcp-1", "frost-caddy-1"),
    "connector": ("geo-insights-connector-1", "geo-insights-monitoring-1", "geo-insights-caddy-1"),
}
CONNECTOR_URL = "https://connector.geo-insights.nl"
# Where frost-backup writes (connector host only). A dump that stops arriving is the one
# backup failure nobody would otherwise see: frost-backup only writes to journalctl, and a
# silently broken backup is worse than none, because it is trusted.
BACKUP_DIR = Path("/var/backups/frost")
# meta runs nightly and full on Sundays; both limits allow one missed run plus slack.
BACKUP_MAX_AGE_HOURS = {"meta": 30.0, "full": 9 * 24.0}
# The offsite push writes this stamp on success. Checked only where the push is configured,
# so a host without offsite does not report a problem it was never asked to solve.
OFFSITE_CONF = Path("/etc/frost-offsite.conf")
OFFSITE_STAMP = Path("/var/lib/frost-offsite.last")
OFFSITE_MAX_AGE_HOURS = 30.0
MAX_QUEUE_MB = 10
# The sources that normally deliver all day. One can be down at its owner; two at once points at us.
STEADY_SOURCES = ("sensor_community", "samen_meten", "knmi_weather", "luchtmeetnet", "ohnics")
NEWEST_ID = ("docker", "exec", "frost-frost-db-1", "sh", "-c",
             'psql -X -At -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c \'select max("ID") from "OBSERVATIONS"\'')

# Weekly OBSERVATIONS slices (docs/designs/frost-partition-upkeep.md). frost-partitions keeps
# 42+ days ready; 21 days left means it has not worked for three weeks. Install this check on
# server 2 after the job's first --execute run: before that the slices end 2027-01-19, which it
# reports from 2026-12-29 on. Until /var/lib/frost-upkeep exists (the job is not installed) it
# says nothing about the job's status file; once it exists, a missing file is reported.
MIN_PARTITION_DAYS = 21.0
PARTITION_STATUS = Path("/var/lib/frost-upkeep/partitions.json")
PARTITION_STATUS_MAX_AGE_HOURS = 50.0  # every --execute run writes it, also one that skips
PARTITION_PROGRESS_MAX_AGE_HOURS = 74.0  # three daily runs without an OK or NOOP
DB_CONTAINER = "frost-frost-db-1"
# Keep identical to CATALOG_QUERY in deploy/frost/frost-partitions (a unit test compares them).
PARTITION_QUERY = """\
select coalesce(json_agg(s order by s.lower nulls first), '[]') from (
  select c.relname as name,
         pt.partdefid = c.oid as is_default,
         extract(epoch from nullif(btrim(m[1], ''''), 'MINVALUE')::timestamptz) as lower,
         extract(epoch from nullif(btrim(m[2], ''''), 'MAXVALUE')::timestamptz) as upper,
         exists (select 1 from pg_index x where x.indrelid = c.oid and x.indisprimary and x.indisvalid) as pkey,
         exists (select 1 from pg_index x join pg_inherits h on h.inhrelid = x.indexrelid
                 where x.indrelid = c.oid and x.indisvalid
                   and h.inhparent = 'public."OBS_DS_PHENTIME"'::regclass) as leaf
  from pg_inherits i
  join pg_class c on c.oid = i.inhrelid
  join pg_partitioned_table pt on pt.partrelid = i.inhparent
  left join lateral regexp_match(pg_get_expr(c.relpartbound, c.oid), 'FROM \\((.*)\\) TO \\((.*)\\)') m on true
  where i.inhparent = 'public."OBSERVATIONS"'::regclass
) s;
"""
# OBS_FUTURE should stay empty: a row there is a reading dated beyond the weekly slices (a sensor
# clock, or slices that ran out). It also stops the job (plan 3.4). Stops at the first row.
FUTURE_ROWS_QUERY = 'select exists (select 1 from only public."OBS_FUTURE" limit 1);\n'

# Sensor.Community retention by copy and swap (plan Part B, 4.4-4.8 and 6.4). Silent until the job
# is installed: no status file and no schema geo_retention. Automatic mode (gate G8) is a line
# retention_execute=on in UPKEEP_CONF; only then is a missing or idle job a problem.
RETENTION_STATUS = Path("/var/lib/frost-upkeep/retention.json")
UPKEEP_CONF = Path("/etc/frost-upkeep.conf")
# A week may be dropped 8 x 24 h after its swap (OBS_OLD 7 days plus the backup check), but only the
# Tuesday 09:45 cron drops: a week swapped by hand on a Monday after 09:45 is just under 8 days old at
# the Tuesday run 8 days later and goes a week after that, on day 15 at 09:45 (review H4: 14 alarmed).
# The age counts whole days since the date in the name, so 15 is silent until the day after.
RETIRED_MAX_DAYS = 15.0
UNDONE_MAX_DAYS = 14.0
STAGE_MAX_HOURS = 24.0  # a keeper being built: the copy takes under an hour, so this is a crash
COPIED_MAX_HOURS = 72.0  # a finished keeper waiting for its swap: before G8 the swap may be a day or two later
RETENTION_LOG_MAX_DAYS = 14.0  # the change log stays on a swapped slice until phase 4
COMPARE_MAX_HOURS = 6.0  # the swap's refresh records the per-source check within the hour; later = it failed
RETENTION_PROGRESS_MAX_DAYS = 8.0  # weekly runs: one missed Tuesday plus a day
# Catalog and the tiny geo_retention tables only: no scan of OBSERVATIONS or its slices. Works
# without geo_retention: runs is read through query_to_xml only when the table exists, because a
# plain reference to a missing table fails the whole statement when it is parsed.
RETENTION_QUERY = """\
select json_build_object(
  'schema', to_regnamespace('geo_retention') is not null,
  'retired', (select coalesce(json_agg(c.relname order by c.relname), '[]')
              from pg_class c join pg_namespace n on n.oid = c.relnamespace
              where n.nspname = 'obs_retired' and c.relkind in ('r', 'p')),
  'stage', (select coalesce(json_agg(c.relname order by c.relname), '[]')
            from pg_class c join pg_namespace n on n.oid = c.relnamespace
            where n.nspname = 'obs_stage' and c.relkind in ('r', 'p')),
  'runs', (select coalesce(json_agg(r order by r.slice), '[]')
           from xmltable('/table/row' passing
                  case when to_regclass('geo_retention.runs') is not null then query_to_xml(
                    'select slice, state, extract(epoch from started_at) as started_at,
                            extract(epoch from copied_at) as copied_at, extract(epoch from swapped_at) as swapped_at,
                            extract(epoch from dropped_at) as dropped_at, extract(epoch from undone_at) as undone_at,
                            case when counts->''compare'' is null then ''none''
                                 when jsonb_array_length(coalesce(counts->''compare''->''diff'', ''[]'')) > 0
                                   or coalesce((counts->''compare''->>''dropped_in_new'')::bigint, 0) > 0 then ''bad''
                                 else ''ok'' end as compare
                     from geo_retention.runs', false, false, '') end
                columns slice text, state text, started_at float8, copied_at float8, swapped_at float8,
                        dropped_at float8, undone_at float8, compare text) r),
  'triggers', (select coalesce(json_agg(c.relname order by c.relname), '[]')
               from pg_trigger t join pg_class c on c.oid = t.tgrelid join pg_namespace n on n.oid = c.relnamespace
               where t.tgname = 'retention_log' and not t.tgisinternal and n.nspname = 'public')
);
"""
# Keep-list sync on server 1 (plan section 5): daily at 09:00 UTC; 36 h allows one missed run.
KEEPLIST_CRON = Path("/etc/cron.d/frost-keeplist-sync")
KEEPLIST_STATUS = Path("/var/lib/frost-keeplist/sync.json")
KEEPLIST_MAX_AGE_HOURS = 36.0



def run(*command: str) -> str:
    return subprocess.run(command, capture_output=True, text=True, timeout=60, check=True).stdout.strip()


def run_sql(sql: str) -> str:
    """One query in FROST's database; the SQL goes in on stdin, the credentials stay in the container."""
    return subprocess.run(["docker", "exec", "-i", DB_CONTAINER, "sh", "-c",
                           'exec psql -X -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f -'],
                          input=sql, capture_output=True, text=True, timeout=60, check=True).stdout.strip()


def fetch_json(url: str) -> Any:
    """The JSON at ``url``; also of a 503, with which /connector/freshness answers while any source is stale."""
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code != 503:
            raise
        return json.load(exc)


def disk_problems(role: str, free_bytes: int) -> list[str]:
    free, limit = free_bytes / 1e9, MIN_FREE_GB[role]
    return [f"disk: {free:.1f} GB free (limit {limit:g})"] if free < limit else []


def container_problems(role: str, listing: str) -> list[str]:
    """``listing``: `docker ps` lines "name status"; a container that is not running is not in it."""
    status = dict(line.split(" ", 1) for line in listing.splitlines() if " " in line)
    out = []
    for name in CONTAINERS[role]:
        if name not in status:
            out.append(f"{name}: not running")
        elif "unhealthy" in status[name]:
            out.append(f"{name}: unhealthy")
    return out


def growth_problems(newest: int, state: Path) -> list[str]:
    """No new observation since the previous run: the sources deliver hundreds a minute."""
    previous = state.read_text().strip() if state.is_file() else ""
    if previous.isdigit() and newest == int(previous):
        return ["FROST: no new observation since the previous check"]
    return []


def connector_problems(health: Any, freshness: Any) -> list[str]:
    out = []
    if health.get("status") != "ok":
        out.append(f"connector: status {health.get('status')}")
    queue = int(health.get("dlq_bytes") or 0) / 1e6
    if queue > MAX_QUEUE_MB:
        out.append(f"connector: {queue:.0f} MB of readings waiting for FROST (limit {MAX_QUEUE_MB})")
    sources = freshness.get("sources", {})
    stale = [name for name in STEADY_SOURCES if sources.get(name, {}).get("stale", True)]
    if len(stale) >= 2:
        out.append(f"connector: no data from {', '.join(stale)}")
    return out


def backup_problems(now: float, directory: Path = BACKUP_DIR) -> list[str]:
    """Backups that have stopped arriving, by the age of the newest dump of each mode."""
    out: list[str] = []
    for mode, limit in BACKUP_MAX_AGE_HOURS.items():
        newest = max(directory.glob(f"frost-{mode}-*.dump"), key=lambda p: p.stat().st_mtime, default=None)
        if newest is None:
            out.append(f"backup: no {mode} dump in {directory}")
            continue
        age = (now - newest.stat().st_mtime) / 3600
        if age > limit:
            out.append(f"backup: newest {mode} dump is {age:.0f} h old (limit {limit:.0f})")
    return out


def offsite_problems(now: float, conf: Path = OFFSITE_CONF, stamp: Path = OFFSITE_STAMP) -> list[str]:
    """An offsite push that has stopped. Silent where offsite is not configured on this host."""
    if not conf.exists():
        return []
    if not stamp.exists():
        return [f"backup: offsite is configured but has never succeeded (no {stamp})"]
    try:
        age = (now - float(stamp.read_text().strip())) / 3600
    except ValueError:
        return [f"backup: offsite stamp {stamp} is unreadable"]
    if age > OFFSITE_MAX_AGE_HOURS:
        return [f"backup: offsite push is {age:.0f} h old (limit {OFFSITE_MAX_AGE_HOURS:.0f})"]
    return []


def partition_problems(catalog: str, future_has_rows: bool, db_log: str,
                       status: Any, status_age_hours: float | None, now: float,
                       installed: bool = True) -> list[str]:
    """Weekly slices running out or malformed, rows rejected for want of a slice, a failed or stuck job.

    ``catalog``: PARTITION_QUERY's JSON; ``db_log``: the database container's recent log;
    ``status``: frost-partitions' status file as JSON (None when absent), ``status_age_hours`` its age;
    ``installed``: whether the job's state directory exists (if not, its status is not judged).
    """
    rows = json.loads(catalog or "[]")
    if not rows:
        return ["partitions: OBSERVATIONS has no partitions"]
    out: list[str] = []
    if any(r["is_default"] for r in rows):
        out.append("partitions: a DEFAULT partition exists")
    for r in rows:
        missing = [what for what, ok in (("primary key", r["pkey"]), ("OBS_DS_PHENTIME index", r["leaf"])) if not ok]
        if missing:
            out.append(f"partitions: {r['name']} has no {' or '.join(missing)}")
    ends = [float(r["upper"]) for r in rows if r["upper"] is not None]
    if ends:
        days = (max(ends) - now) / 86400
        if days < MIN_PARTITION_DAYS:
            out.append(f"partitions: weekly slices end in {math.floor(days)} days (limit {MIN_PARTITION_DAYS:g})")
    if future_has_rows:
        out.append("partitions: OBS_FUTURE holds rows (readings dated beyond the weekly slices; plan 3.4)")
    if "no partition of relation" in db_log:
        out.append("partitions: FROST's database rejected rows for want of a partition")
    if status is None:
        if installed:
            out.append(f"partitions: frost-partitions has never run (no {PARTITION_STATUS})")
        return out
    if status.get("result") == "FAIL":
        out.append(f"partitions: frost-partitions failed: {str(status.get('message', ''))[:160]}")
    elif status.get("unresolved_fail"):
        out.append(f"partitions: frost-partitions failed, only skipped since: {str(status['unresolved_fail'])[:160]}")
    if status_age_hours is not None and status_age_hours > PARTITION_STATUS_MAX_AGE_HOURS:
        out.append(f"partitions: frost-partitions last ran {status_age_hours:.0f} h ago")
    if status.get("result") == "FAIL" or status.get("unresolved_fail") or status.get("result") in ("OK", "NOOP"):
        return out  # already reported, or progress right now
    # Hours since the last OK or NOOP; before the first one, since the first status was written.
    progress = status.get("last_progress")
    since = progress or status.get("first_run")
    if since is None:
        out.append(f"partitions: frost-partitions has not finished a run yet (last: {status.get('result')})")
        return out
    try:
        hours = (now - dt.datetime.fromisoformat(since).timestamp()) / 3600
    except (TypeError, ValueError):
        out.append(f"partitions: frost-partitions status has an unreadable time: {str(since)[:40]}")
        return out
    if hours > PARTITION_PROGRESS_MAX_AGE_HOURS:
        what = f"for {hours:.0f} h" if progress else f"in the {hours:.0f} h since its first run"
        out.append(f"partitions: frost-partitions has not finished a run {what} "
                   f"(last: {status.get('result')}: {str(status.get('message', ''))[:100]})")
    return out


def read_partition_status(path: Path, now: float) -> tuple[Any, float | None]:
    """The job's status file as JSON and its age in hours; (None, None) when it is absent."""
    if not path.is_file():
        return None, None
    return json.loads(path.read_text()), (now - path.stat().st_mtime) / 3600


def retention_auto_on(conf: str) -> bool:
    """Whether UPKEEP_CONF (key=value lines, # comments) switches automatic retention on. The last line wins."""
    on = False
    for line in conf.splitlines():
        key, sep, value = line.split("#", 1)[0].partition("=")
        if sep and key.strip() == "retention_execute":
            on = value.strip() == "on"
    return on


def _suffix_age_days(name: str, marker: str, now: float) -> int | None:
    """Whole days since the UTC date in ``<slice><marker><YYYYMMDD>``; None when the name has no such date."""
    head, sep, day = name.rpartition(marker)
    if not (sep and head and len(day) == 8 and day.isdigit()):
        return None
    try:
        start = dt.datetime.strptime(day, "%Y%m%d").replace(tzinfo=dt.UTC)
    except ValueError:
        return None
    return math.floor((now - start.timestamp()) / 86400)


def retention_problems(status: Any, status_age_hours: float | None, catalog: str, now: float,
                       auto_on: bool) -> list[str]:
    """A failed or stopped retention run, slices or keepers left behind, a change log that outlives its slice,
    and (automatic mode only) a job that has stopped finishing runs.

    ``status``: frost-retention's status file as JSON (None when absent), ``status_age_hours`` its age;
    ``catalog``: RETENTION_QUERY's JSON; ``auto_on``: retention_execute=on in UPKEEP_CONF (after gate G8).
    """
    cat = json.loads(catalog or "{}")
    if status is None and not cat.get("schema") and not auto_on:
        return []  # not installed
    out: list[str] = []
    if status is not None:
        command = " ".join(str(x) for x in (status.get("command"), status.get("slice")) if x)
        what = f" ({command})" if command else ""
        if status.get("result") in ("FAIL", "STOP"):
            verb = "failed" if status["result"] == "FAIL" else "stopped"
            out.append(f"retention: frost-retention {verb}{what}: {str(status.get('message', ''))[:200]}")
        for e in status.get("unresolved") or []:  # one per week and command (frost-retention's carry_forward)
            if not isinstance(e, dict) or not e.get("fail"):
                continue
            week = f" of {e['slice']}" if e.get("slice") else ""
            ran = f" ({e['command']})" if e.get("command") else ""
            out.append(f"retention: frost-retention failed or stopped{week}{ran} and no run of that week has cleared it "
                       f"since: {str(e['fail'])[:200]}")

    runs = {r.get("slice"): r for r in cat.get("runs") or []}

    def hours_since(row: dict[str, Any], field: str) -> float | None:
        stamp = row.get(field)
        return None if stamp is None else (now - float(stamp)) / 3600

    for name in cat.get("retired") or []:
        days = _suffix_age_days(name, "_retired_", now)
        if days is None:
            out.append(f"retention: obs_retired holds {name}, not named <slice>_retired_<YYYYMMDD>")
        elif days > RETIRED_MAX_DAYS:
            out.append(f"retention: retired slice {name} is {days} days old "
                       f"(limit {RETIRED_MAX_DAYS:g}; not dropped)")
    for slice_, row in sorted(runs.items(), key=lambda kv: str(kv[0])):
        hours = hours_since(row, "started_at")
        limit = {"copying": STAGE_MAX_HOURS, "copied": COPIED_MAX_HOURS}.get(str(row.get("state")))
        if limit is not None and hours is not None and hours > limit:
            out.append(f"retention: {slice_} has been {row['state']} for {hours:.0f} h "
                       f"since its copy began (limit {limit:g})")
    for slice_, row in sorted(runs.items(), key=lambda kv: str(kv[0])):
        if row.get("state") != "swapped":
            continue
        if row.get("compare") == "bad":
            out.append(f"retention: the per-source check of {slice_} failed since its swap "
                       "(only SC may go down): run undo before the drop")
        elif row.get("compare") == "none":
            hours = hours_since(row, "swapped_at")
            if hours is not None and hours > COMPARE_MAX_HOURS:
                out.append(f"retention: {slice_} was swapped {hours:.0f} h ago and has no per-source check "
                           f"(limit {COMPARE_MAX_HOURS:g} h): run refresh --slice {slice_}")
    for name in cat.get("stage") or []:
        if "_undone_" in name:
            days = _suffix_age_days(name, "_undone_", now)
            if days is None or days > UNDONE_MAX_DAYS:
                age = "of unknown age" if days is None else f"{days} days old"
                out.append(f"retention: obs_stage holds {name}, {age} (limit {UNDONE_MAX_DAYS:g})")
            continue
        keeper_of = name.removesuffix("_keep") if name.endswith("_keep") else None
        if keeper_of is None or runs.get(keeper_of, {}).get("state") not in ("copying", "copied"):
            out.append(f"retention: obs_stage holds {name} with no copy under way (left behind)")
    for name in cat.get("triggers") or []:
        row = runs.get(name, {})
        if row.get("state") not in ("copying", "copied", "swapped"):
            out.append(f"retention: retention_log trigger on {name}, which has no copy or swap under way")
            continue
        hours = hours_since(row, "swapped_at")
        if row["state"] == "swapped" and hours is not None and hours / 24 > RETENTION_LOG_MAX_DAYS:
            out.append(f"retention: retention_log trigger on {name}, swapped {hours / 24:.1f} days ago "
                       f"(limit {RETENTION_LOG_MAX_DAYS:g}; old slice not dropped)")

    if not auto_on:
        return out
    if status is None:
        out.append(f"retention: automatic retention is on but frost-retention has never run (no {RETENTION_STATUS})")
        return out
    limit = RETENTION_PROGRESS_MAX_DAYS
    if status_age_hours is not None and status_age_hours / 24 > limit:
        out.append(f"retention: frost-retention last ran {status_age_hours / 24:.1f} days ago (limit {limit:g})")
    progress = status.get("last_progress")
    if not progress:
        out.append("retention: automatic retention is on but frost-retention has never finished a run "
                   f"(last: {status.get('result')})")
        return out
    try:
        idle = (now - dt.datetime.fromisoformat(progress).timestamp()) / 86400
    except (TypeError, ValueError):
        out.append(f"retention: frost-retention status has an unreadable time: {str(progress)[:40]}")
        return out
    if idle > limit:
        out.append(f"retention: frost-retention has not finished a run for {idle:.1f} days "
                   f"(limit {limit:g}; last: {status.get('result')}: {str(status.get('message', ''))[:100]})")
    return out


def keeplist_problems(now: float, cron: Path = KEEPLIST_CRON, status: Path = KEEPLIST_STATUS) -> list[str]:
    """A keep-list sync that failed, or has not ended OK for KEEPLIST_MAX_AGE_HOURS (server 1). A SKIP
    (the backup hours; a manual run then) is fine while the last OK is recent. Silent where the
    sync is not installed."""
    if not cron.exists():
        return []
    if not status.is_file():
        return [f"keeplist: the keep-list sync is installed but has never run (no {status})"]
    try:
        data = json.loads(status.read_text())
        result = data.get("result")
    except (ValueError, AttributeError):
        return [f"keeplist: sync status {status} is unreadable"]
    out = []
    if result not in ("OK", "SKIP"):
        out.append(f"keeplist: the keep-list sync ended {result}: {str(data.get('message', ''))[:200]}")
    limit = KEEPLIST_MAX_AGE_HOURS
    age = (now - status.stat().st_mtime) / 3600
    if age > limit:
        out.append(f"keeplist: the keep-list sync last ran {age:.0f} h ago (limit {limit:g})")
        return out
    last_ok = data.get("last_ok")
    try:
        ok_age = None if last_ok is None else (now - dt.datetime.fromisoformat(last_ok).timestamp()) / 3600
    except (TypeError, ValueError):
        return [*out, f"keeplist: sync status {status} has an unreadable last_ok"]
    if ok_age is None:
        if result == "SKIP":
            out.append("keeplist: the keep-list sync has never ended OK (last: SKIP)")
    elif ok_age > limit:
        out.append(f"keeplist: the keep-list sync last ended OK {ok_age:.0f} h ago (limit {limit:g}; last: {result})")
    return out


def problems(role: str) -> tuple[list[str], int | None]:
    """What is wrong now, and (FROST server) the newest observation id. A check that cannot run is a problem."""
    out = disk_problems(role, shutil.disk_usage("/").free)
    newest: int | None = None

    def attempt(name: str, check: Callable[[], list[str]]) -> None:
        try:
            out.extend(check())
        except Exception as exc:  # the type only: a message can hold a command line or a URL
            out.append(f"{name}: check failed ({type(exc).__name__})")

    attempt("docker", lambda: container_problems(role, run("docker", "ps", "--format", "{{.Names}} {{.Status}}")))
    if role == "frost":
        def growth() -> list[str]:
            nonlocal newest
            newest = int(run(*NEWEST_ID))
            return growth_problems(newest, STATE_FILE)

        attempt("FROST database", growth)

        def partitions() -> list[str]:
            now = time.time()
            log = subprocess.run(["docker", "logs", "--since", "16m", DB_CONTAINER],
                                 capture_output=True, text=True, timeout=60, check=True)
            status, age = read_partition_status(PARTITION_STATUS, now)
            return partition_problems(run_sql(PARTITION_QUERY), run_sql(FUTURE_ROWS_QUERY) == "t",
                                      log.stdout + log.stderr, status, age, now,
                                      installed=PARTITION_STATUS.parent.is_dir())

        attempt("partitions", partitions)

        def retention() -> list[str]:
            now = time.time()
            status, age = read_partition_status(RETENTION_STATUS, now)
            auto_on = UPKEEP_CONF.is_file() and retention_auto_on(UPKEEP_CONF.read_text())
            return retention_problems(status, age, run_sql(RETENTION_QUERY), now, auto_on)

        attempt("retention", retention)
    else:
        attempt("connector", lambda: connector_problems(
            fetch_json(f"{CONNECTOR_URL}/health"), fetch_json(f"{CONNECTOR_URL}/connector/freshness")))
        attempt("backup", lambda: backup_problems(time.time()))
        attempt("offsite", lambda: offsite_problems(time.time()))
        attempt("keeplist", lambda: keeplist_problems(time.time(), KEEPLIST_CRON, KEEPLIST_STATUS))
    return out, newest


def ping(url: str, found: list[str]) -> None:
    target = url.rstrip("/") + ("/fail" if found else "")
    for attempt in range(3):
        try:
            urllib.request.urlopen(target, data="\n".join(found or ["ok"]).encode(), timeout=10).close()
            return
        except OSError:
            if attempt == 2:
                raise
            time.sleep(5)


def main(argv: list[str]) -> int:
    dry_run = "--dry-run" in argv
    roles = [a for a in argv if a != "--dry-run"]
    if len(roles) != 1 or roles[0] not in CONTAINERS:
        print("usage: server_health.py frost|connector [--dry-run]", file=sys.stderr)
        return 2
    found, newest = problems(roles[0])
    if found and not dry_run:
        time.sleep(RECHECK_SECONDS)
        found, newest = problems(roles[0])
    print("; ".join(found) or "ok")
    if dry_run:
        return 1 if found else 0
    if newest is not None:
        STATE_FILE.write_text(str(newest))
    try:
        ping(URL_FILE.read_text().strip(), found)
    except Exception as exc:  # not the message: it can name the URL
        print(f"ping failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
