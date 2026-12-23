"""deploy/server_health.py: when the servers' warning mail goes out. No network, no docker."""

from __future__ import annotations

import datetime as dt
import json
import os
from email.message import Message
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

from deploy import server_health as sh

GOOD = {"status": "ok", "dlq_bytes": 0}


def _fresh(*stale: str) -> dict[str, Any]:
    return {"sources": {name: {"stale": name in stale} for name in (*sh.STEADY_SOURCES, "kafka")}}


def test_disk_warns_below_the_limit():
    """protects=a warning while there is still time; fails_when=a filling disk stays silent or a roomy one mails."""
    assert sh.disk_problems("frost", int(20.1e9)) == []
    assert sh.disk_problems("frost", int(19.2e9)) == ["disk: 19.2 GB free (limit 20)"]


def test_containers_missing_or_unhealthy():
    """protects=a stopped, restarting-away or unhealthy container is named; fails_when=`docker ps` omits it and
    nobody notices; no_claim=containers outside the list."""
    listing = "frost-frost-db-1 Up 1 hour (healthy)\nfrost-frost-server-1 Up 2 hours (unhealthy)\nfrost-caddy-1 Up 4 weeks"
    assert sh.container_problems("frost", listing) == ["frost-frost-server-1: unhealthy", "frost-mcp-1: not running"]


def test_growth_needs_a_previous_run(tmp_path: Path):
    """protects=no new observation between two runs is reported; fails_when=the first run mails."""
    state = tmp_path / "last"
    assert sh.growth_problems(10, state) == []
    state.write_text("10")
    assert sh.growth_problems(11, state) == []
    assert sh.growth_problems(10, state) == ["FROST: no new observation since the previous check"]


def _dump(directory: Path, name: str, age_hours: float, now: float) -> None:
    f = directory / name
    f.write_bytes(b"PGDMP")
    import os
    os.utime(f, (now - age_hours * 3600, now - age_hours * 3600))


def test_backup_missing_dumps_are_reported(tmp_path: Path):
    """protects=a backup that never ran is reported; fails_when=an empty backup directory looks healthy."""
    assert sorted(sh.backup_problems(1_000_000.0, tmp_path)) == [
        f"backup: no full dump in {tmp_path}",
        f"backup: no meta dump in {tmp_path}",
    ]


def test_backup_fresh_dumps_are_silent(tmp_path: Path):
    """protects=a working backup does not mail; fails_when=every run reports a problem."""
    now = 1_000_000.0
    _dump(tmp_path, "frost-meta-20261215T032000Z.dump", 2, now)
    _dump(tmp_path, "frost-full-20261214T034000Z.dump", 30, now)
    assert sh.backup_problems(now, tmp_path) == []


def test_backup_stale_dumps_are_reported(tmp_path: Path):
    """protects=frost-backup silently stopping is caught; fails_when=a dead backup is trusted."""
    now = 1_000_000.0
    _dump(tmp_path, "frost-meta-20261210T032000Z.dump", 53, now)
    _dump(tmp_path, "frost-full-20261101T034000Z.dump", 24 * 20, now)
    assert sorted(sh.backup_problems(now, tmp_path)) == [
        "backup: newest full dump is 480 h old (limit 216)",
        "backup: newest meta dump is 53 h old (limit 30)",
    ]


def test_backup_judges_only_the_newest_dump(tmp_path: Path):
    """protects=old dumps beside a fresh one do not mail; fails_when=retention looks like staleness."""
    now = 1_000_000.0
    for age in (2, 50, 200, 400):
        _dump(tmp_path, f"frost-meta-2026121{age % 10}T0320{age % 60:02d}Z.dump", age, now)
    _dump(tmp_path, "frost-full-20261214T034000Z.dump", 30, now)
    assert sh.backup_problems(now, tmp_path) == []


def test_offsite_is_silent_when_not_configured(tmp_path: Path):
    """protects=a host without offsite does not mail; fails_when=every connector run reports offsite."""
    assert sh.offsite_problems(1_000_000.0, tmp_path / "absent.conf", tmp_path / "absent.last") == []


def test_offsite_configured_but_never_ran(tmp_path: Path):
    """protects=an offsite push that never worked is caught; fails_when=configuring it is mistaken for doing it."""
    conf = tmp_path / "frost-offsite.conf"
    conf.write_text("export RESTIC_REPOSITORY=sftp:x@y:/z\n")
    stamp = tmp_path / "frost-offsite.last"
    assert sh.offsite_problems(1_000_000.0, conf, stamp) == [
        f"backup: offsite is configured but has never succeeded (no {stamp})",
    ]


@pytest.mark.parametrize(("age_hours", "expected_count"), [(2.0, 0), (29.0, 0), (53.0, 1)])
def test_offsite_staleness(tmp_path: Path, age_hours: float, expected_count: int):
    """protects=an offsite push that stopped is caught; fails_when=a stale offsite copy is trusted."""
    now = 1_000_000.0
    conf = tmp_path / "frost-offsite.conf"
    conf.write_text("export RESTIC_REPOSITORY=sftp:x@y:/z\n")
    stamp = tmp_path / "frost-offsite.last"
    stamp.write_text(str(now - age_hours * 3600))
    assert len(sh.offsite_problems(now, conf, stamp)) == expected_count


@pytest.mark.parametrize(("health", "freshness", "expected"), [
    (GOOD, _fresh("kafka"), []),
    (GOOD, _fresh("samen_meten"), []),
    (GOOD, _fresh("samen_meten", "ohnics"), ["connector: no data from samen_meten, ohnics"]),
    (GOOD, {}, [f"connector: no data from {', '.join(sh.STEADY_SOURCES)}"]),
    ({"status": "ok", "dlq_bytes": 52_000_000}, _fresh(), ["connector: 52 MB of readings waiting for FROST (limit 10)"]),
    ({"status": "degraded"}, _fresh(), ["connector: status degraded"]),
])
def test_connector(health: Any, freshness: Any, expected: list[str]):
    """protects=a filling retry queue (FROST down) and several silent sources are reported; fails_when=one source
    down at its owner mails, or an empty answer counts as healthy."""
    assert sh.connector_problems(health, freshness) == expected


def test_freshness_is_read_from_a_503(monkeypatch: pytest.MonkeyPatch):
    """protects=a stale source (503 with the JSON) is judged by its content; fails_when=TGV's silence alone mails,
    or another HTTP error counts as data."""
    def answer(code: int) -> None:
        def urlopen(url: str, timeout: int) -> Any:
            raise sh.urllib.error.HTTPError(url, code, "", Message(), BytesIO(b'{"sources": {}}'))

        monkeypatch.setattr(sh.urllib.request, "urlopen", urlopen)

    answer(503)
    assert sh.fetch_json("https://c.invalid/x") == {"sources": {}}
    answer(502)
    with pytest.raises(sh.urllib.error.HTTPError):
        sh.fetch_json("https://c.invalid/x")


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    seen: dict[str, Any] = {"pings": [], "sleeps": [], "rounds": []}
    (tmp_path / "url").write_text("https://ping.invalid/secret\n")
    monkeypatch.setattr(sh, "URL_FILE", tmp_path / "url")
    monkeypatch.setattr(sh, "STATE_FILE", tmp_path / "state")
    monkeypatch.setattr(sh.time, "sleep", seen["sleeps"].append)
    monkeypatch.setattr(sh, "ping", lambda url, found: seen["pings"].append((url, found)))
    monkeypatch.setattr(sh, "problems", lambda role: seen["rounds"].pop(0))
    return seen


def test_a_problem_that_is_gone_after_the_pause_is_not_reported(host: dict[str, Any]):
    """protects=a redeploy sends no mail; fails_when=the first look alone decides."""
    host["rounds"] = [(["x: unhealthy"], 5), ([], 6)]
    assert sh.main(["frost"]) == 0
    assert host["pings"] == [("https://ping.invalid/secret", [])] and host["sleeps"] == [sh.RECHECK_SECONDS]


def test_a_lasting_problem_is_reported(host: dict[str, Any]):
    """protects=a lasting problem reaches the fail ping; fails_when=it is swallowed."""
    host["rounds"] = [(["disk"], 5), (["disk"], 5)]
    assert sh.main(["frost"]) == 1
    assert host["pings"] == [("https://ping.invalid/secret", ["disk"])]


def test_dry_run_pings_nothing(host: dict[str, Any], capsys: pytest.CaptureFixture[str]):
    """protects=--dry-run only prints; fails_when=it pings or moves the state on."""
    host["rounds"] = [([], 5)]
    assert sh.main(["frost", "--dry-run"]) == 0
    assert host["pings"] == [] and not sh.STATE_FILE.exists() and capsys.readouterr().out == "ok\n"


def test_failure_ping_goes_to_fail_and_a_failed_ping_hides_the_url(monkeypatch: pytest.MonkeyPatch, host: dict[str, Any],
                                                                  capsys: pytest.CaptureFixture[str]):
    """protects=the URL never reaches the log; fails_when=an exception message prints it."""
    def broken(url: str, found: list[str]) -> None:
        raise OSError(url)

    monkeypatch.setattr(sh, "ping", broken)
    host["rounds"] = [([], 5)]
    assert sh.main(["frost"]) == 1
    captured = capsys.readouterr()
    assert "secret" not in captured.out + captured.err and "ping failed (OSError)" in captured.err


def test_ping_target(monkeypatch: pytest.MonkeyPatch):
    """protects=problems use the /fail address with their text; fails_when=a failing server reports success."""
    calls: list[tuple[str, bytes]] = []

    class _Resp:
        def close(self) -> None: ...

    monkeypatch.setattr(sh.urllib.request, "urlopen", lambda url, data, timeout: (calls.append((url, data)), _Resp())[1])
    sh.ping("https://p/x", [])
    sh.ping("https://p/x", ["disk", "docker"])
    assert calls == [("https://p/x", b"ok"), ("https://p/x/fail", b"disk\ndocker")]


# ---- weekly OBSERVATIONS slices (docs/designs/frost-partition-upkeep.md) ----

DAY = 86400.0
NOW = 1_799_746_200.0  # 2027-01-12 09:30Z


def _slices(end_days: float, **changes: Any) -> str:
    """OBS_OLD, two weeks, OBS_FUTURE from NOW + end_days, as PARTITION_QUERY prints them."""
    end = NOW + end_days * DAY
    rows = [
        {"name": "OBS_OLD", "is_default": False, "lower": None, "upper": end - 14 * DAY, "pkey": True, "leaf": True},
        {"name": "OBS_A", "is_default": False, "lower": end - 14 * DAY, "upper": end - 7 * DAY, "pkey": True, "leaf": True},
        {"name": "OBS_B", "is_default": False, "lower": end - 7 * DAY, "upper": end, "pkey": True, "leaf": True},
        {"name": "OBS_FUTURE", "is_default": False, "lower": end, "upper": None, "pkey": True, "leaf": True},
    ]
    for name, fields in changes.items():
        next(r for r in rows if r["name"] == name).update(fields)
    return json.dumps(rows)


def _partitions(catalog: str, rows: bool = False, log: str = "", status: Any = None, age: float | None = 1.0) -> list[str]:
    return sh.partition_problems(catalog, rows, log, {"result": "OK"} if status is None else status, age, NOW)


def test_partitions_healthy_is_silent():
    """protects=a normal day mails nothing; fails_when=the check cries wolf and gets ignored."""
    assert _partitions(_slices(48.6)) == []
    assert _partitions(_slices(21.0)) == []


def test_partitions_running_out_is_reported():
    """protects=three weeks' notice when the job has stopped working; fails_when=the slices run out unseen
    (then every new reading lands in OBS_FUTURE and the next top-up refuses to run)."""
    assert _partitions(_slices(20.4)) == ["partitions: weekly slices end in 20 days (limit 21)"]
    # rounded down: 20.99 days must not read "21 days (limit 21)"
    assert _partitions(_slices(20.99)) == ["partitions: weekly slices end in 20 days (limit 21)"]


def test_partitions_bad_shapes_are_reported():
    """protects=a DEFAULT slice or a slice without its key or index is named; fails_when=a hand-made slice
    slips past the job's checks (no key = duplicate ids; no leaf = seq scans)."""
    found = _partitions(_slices(48.6, OBS_A={"pkey": False}, OBS_B={"leaf": False, "pkey": False},
                                OBS_OLD={"is_default": True}))
    assert found == [
        "partitions: a DEFAULT partition exists",
        "partitions: OBS_A has no primary key",
        "partitions: OBS_B has no primary key or OBS_DS_PHENTIME index",
    ]
    assert sh.partition_problems("[]", False, "", {"result": "OK"}, 1.0, NOW) == ["partitions: OBSERVATIONS has no partitions"]


def test_partitions_rows_in_future_and_rejected_rows_are_reported():
    """protects=both ways readings outrun the slices show up; fails_when=OBS_FUTURE fills, or PostgreSQL
    refuses rows, and nobody hears of it."""
    log = 'ERROR:  no partition of relation "OBSERVATIONS" found for row\n'
    assert _partitions(_slices(48.6), rows=True, log=log) == [
        "partitions: OBS_FUTURE holds rows (readings dated beyond the weekly slices; plan 3.4)",
        "partitions: FROST's database rejected rows for want of a partition",
    ]


def test_partitions_job_status_is_reported():
    """protects=a failed, missing or stopped frost-partitions is mailed; fails_when=the job dies quietly and the
    first sign is the 21-day warning; no_claim=SKIP and NOOP, which are normal."""
    slices = _slices(48.6)
    assert sh.partition_problems(slices, False, "", None, None, NOW) == [
        f"partitions: frost-partitions has never run (no {sh.PARTITION_STATUS})"]
    failed = _partitions(slices, status={"result": "FAIL", "message": "x" * 500})
    assert failed == ["partitions: frost-partitions failed: " + "x" * 160]
    recent = dt.datetime.fromtimestamp(NOW - 30 * 3600, dt.UTC).isoformat()
    assert _partitions(slices, status={"result": "SKIP", "last_progress": recent}, age=49.0) == []
    assert _partitions(slices, status={"result": "NOOP"}, age=51.0) == ["partitions: frost-partitions last ran 51 h ago"]


def test_partitions_job_not_installed_is_silent():
    """protects=installing this check before the job sends no mail about the job's missing status file, while
    the horizon check still runs; fails_when=an early install mails "never run" every 15 minutes."""
    assert sh.partition_problems(_slices(48.6), False, "", None, None, NOW, installed=False) == []
    assert sh.partition_problems(_slices(10.0), False, "", None, None, NOW, installed=False) == [
        "partitions: weekly slices end in 10 days (limit 21)"]


def test_partitions_skips_without_progress_are_reported():
    """protects=a job that only skips (stuck Liquibase lock, a long pg_dump) or skips after a FAIL is mailed
    within days; fails_when=every SKIP resets the age and nothing shows until the 21-day warning."""
    slices = _slices(48.6)
    old = dt.datetime.fromtimestamp(NOW - 80 * 3600, dt.UTC).isoformat()
    assert _partitions(slices, status={"result": "SKIP", "message": "1 pg_dump session(s) running",
                                       "last_progress": old}) == [
        "partitions: frost-partitions has not finished a run for 80 h (last: SKIP: 1 pg_dump session(s) running)"]
    assert _partitions(slices, status={"result": "SKIP", "message": "m"}) == [
        "partitions: frost-partitions has not finished a run yet (last: SKIP)"]
    assert _partitions(slices, status={"result": "SKIP", "unresolved_fail": "locks", "last_progress": old}) == [
        "partitions: frost-partitions failed, only skipped since: locks"]
    # before the first OK or NOOP, the three days count from the first status written
    recent = dt.datetime.fromtimestamp(NOW - 30 * 3600, dt.UTC).isoformat()
    assert _partitions(slices, status={"result": "SKIP", "message": "m", "first_run": recent}) == []
    assert _partitions(slices, status={"result": "SKIP", "message": "m", "first_run": old}) == [
        "partitions: frost-partitions has not finished a run in the 80 h since its first run (last: SKIP: m)"]


def test_partitions_odd_status_does_not_hide_other_problems():
    """protects=a hand-edited or damaged time, and a FAIL that is also old, are reported next to the horizon
    check; fails_when=one bad field turns the whole check into "check failed" and hides "slices end in N days"."""
    assert _partitions(_slices(10.0), status={"result": "SKIP", "message": "m", "last_progress": 12}) == [
        "partitions: weekly slices end in 10 days (limit 21)",
        "partitions: frost-partitions status has an unreadable time: 12"]
    assert _partitions(_slices(48.6), status={"result": "SKIP", "last_progress": "yesterday"}) == [
        "partitions: frost-partitions status has an unreadable time: yesterday"]
    assert _partitions(_slices(48.6), status={"result": "FAIL", "message": "m"}, age=51.0) == [
        "partitions: frost-partitions failed: m", "partitions: frost-partitions last ran 51 h ago"]


def test_partition_status_file(tmp_path: Path):
    """protects=the status file is read with its age; fails_when=a missing file raises instead of reporting."""
    path = tmp_path / "partitions.json"
    assert sh.read_partition_status(path, NOW) == (None, None)
    path.write_text('{"result": "OK"}')
    os.utime(path, (NOW - 3 * 3600, NOW - 3 * 3600))
    status, age = sh.read_partition_status(path, NOW)
    assert status == {"result": "OK"} and age == pytest.approx(3.0)


def test_partition_commands(monkeypatch: pytest.MonkeyPatch):
    """protects=run_sql sends the SQL on stdin to psql inside the database container (credentials from the
    container's environment, never a command line), with a timeout; fails_when=the command line breaks and
    every check reports "check failed", or a hung docker blocks the cron run."""
    calls: list[tuple[Any, dict[str, Any]]] = []

    def fake_run(command: Any, **kwargs: Any) -> Any:
        calls.append((command, kwargs))
        return sh.subprocess.CompletedProcess(command, 0, "f\n", "")

    monkeypatch.setattr(sh.subprocess, "run", fake_run)
    assert sh.run_sql(sh.FUTURE_ROWS_QUERY) == "f"
    command, kwargs = calls[0]
    assert command == ["docker", "exec", "-i", "frost-frost-db-1", "sh", "-c",
                       'exec psql -X -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f -']
    assert kwargs["input"] == sh.FUTURE_ROWS_QUERY and kwargs["timeout"] == 60 and kwargs["check"] is True


def test_partitions_check_runs_on_the_frost_server_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """protects=the frost role runs the partition check, reads the database log of the last 16 minutes and
    reports a check that cannot run; fails_when=it is never wired in, or a broken query passes as healthy."""
    sql_seen: list[str] = []
    monkeypatch.setattr(sh.shutil, "disk_usage", lambda path: type("U", (), {"free": int(100e9)})())
    monkeypatch.setattr(sh, "run", lambda *cmd: "1" if cmd[0] == "docker" and "exec" in cmd else "")
    monkeypatch.setattr(sh, "STATE_FILE", tmp_path / "state")
    monkeypatch.setattr(sh, "PARTITION_STATUS", tmp_path / "partitions.json")
    monkeypatch.setattr(sh, "container_problems", lambda role, listing: [])
    commands: list[Any] = []

    def fake_run(command: Any, **kwargs: Any) -> Any:
        commands.append((command, kwargs.get("timeout")))
        return sh.subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(sh.subprocess, "run", fake_run)

    def run_sql(sql: str) -> str:
        sql_seen.append(sql)
        if sql == sh.PARTITION_QUERY:
            return _slices(48.6)
        return "f"

    monkeypatch.setattr(sh, "run_sql", run_sql)
    (tmp_path / "partitions.json").write_text('{"result": "OK"}')
    monkeypatch.setattr(sh.time, "time", lambda: NOW)
    os.utime(tmp_path / "partitions.json", (NOW, NOW))
    found, _newest = sh.problems("frost")
    assert found == [] and sql_seen == [sh.PARTITION_QUERY, sh.FUTURE_ROWS_QUERY]
    assert (["docker", "logs", "--since", "16m", "frost-frost-db-1"], 60) in commands

    def broken(sql: str) -> str:
        raise sh.subprocess.CalledProcessError(1, ["docker"])

    monkeypatch.setattr(sh, "run_sql", broken)
    assert sh.problems("frost")[0] == ["partitions: check failed (CalledProcessError)"]
    sql_seen.clear()
    monkeypatch.setattr(sh, "run_sql", run_sql)
    monkeypatch.setattr(sh, "fetch_json", lambda url: GOOD if url.endswith("/health") else _fresh())
    monkeypatch.setattr(sh, "backup_problems", lambda now: [])
    monkeypatch.setattr(sh, "offsite_problems", lambda now: [])
    assert sh.problems("connector")[0] == [] and sql_seen == []
