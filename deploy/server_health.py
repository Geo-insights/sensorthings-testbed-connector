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

import json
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


def run(*command: str) -> str:
    return subprocess.run(command, capture_output=True, text=True, timeout=60, check=True).stdout.strip()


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
    else:
        attempt("connector", lambda: connector_problems(
            fetch_json(f"{CONNECTOR_URL}/health"), fetch_json(f"{CONNECTOR_URL}/connector/freshness")))
        attempt("backup", lambda: backup_problems(time.time()))
        attempt("offsite", lambda: offsite_problems(time.time()))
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
