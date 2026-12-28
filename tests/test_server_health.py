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
    monkeypatch.setattr(sh, "RETENTION_STATUS", tmp_path / "retention.json")
    monkeypatch.setattr(sh, "UPKEEP_CONF", tmp_path / "frost-upkeep.conf")
    monkeypatch.setattr(sh, "KEEPLIST_CRON", tmp_path / "frost-keeplist-sync")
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
        if sql == sh.RETENTION_QUERY:
            return _catalog(schema=False)
        return "f"

    monkeypatch.setattr(sh, "run_sql", run_sql)
    (tmp_path / "partitions.json").write_text('{"result": "OK"}')
    monkeypatch.setattr(sh.time, "time", lambda: NOW)
    os.utime(tmp_path / "partitions.json", (NOW, NOW))
    found, _newest = sh.problems("frost")
    assert found == [] and sql_seen == [sh.PARTITION_QUERY, sh.FUTURE_ROWS_QUERY, sh.RETENTION_QUERY]
    assert (["docker", "logs", "--since", "16m", "frost-frost-db-1"], 60) in commands

    def broken(sql: str) -> str:
        raise sh.subprocess.CalledProcessError(1, ["docker"])

    monkeypatch.setattr(sh, "run_sql", broken)
    assert sh.problems("frost")[0] == ["partitions: check failed (CalledProcessError)",
                                       "retention: check failed (CalledProcessError)"]
    sql_seen.clear()
    monkeypatch.setattr(sh, "run_sql", run_sql)
    monkeypatch.setattr(sh, "fetch_json", lambda url: GOOD if url.endswith("/health") else _fresh())
    monkeypatch.setattr(sh, "backup_problems", lambda now: [])
    monkeypatch.setattr(sh, "offsite_problems", lambda now: [])
    assert sh.problems("connector")[0] == [] and sql_seen == []


# ---- Sensor.Community retention (plan Part B, 6.4) ----

H = 3600.0


def _catalog(schema: bool = True, retired: tuple[str, ...] = (), stage: tuple[str, ...] = (),
             runs: tuple[dict[str, Any], ...] = (), triggers: tuple[str, ...] = ()) -> str:
    """As RETENTION_QUERY prints it."""
    return json.dumps({"schema": schema, "retired": list(retired), "stage": list(stage),
                       "runs": list(runs), "triggers": list(triggers)})


def _run(slice_: str, state: str, started_h: float = 1.0, swapped_h: float | None = None) -> dict[str, Any]:
    """A geo_retention.runs row; the times are hours before NOW, as epoch seconds."""
    return {"slice": slice_, "state": state, "started_at": NOW - started_h * H, "copied_at": None,
            "swapped_at": None if swapped_h is None else NOW - swapped_h * H, "dropped_at": None, "undone_at": None}


def _iso(hours_ago: float) -> str:
    return dt.datetime.fromtimestamp(NOW - hours_ago * H, dt.UTC).isoformat()


OK_STATUS = {"result": "OK", "command": "report", "slice": None, "message": "m", "first_run": _iso(500),
             "last_progress": _iso(30)}


def _retention(status: Any = OK_STATUS, catalog: str | None = None, age: float | None = 30.0,
               auto_on: bool = False) -> list[str]:
    return sh.retention_problems(status, age, _catalog() if catalog is None else catalog, NOW, auto_on)


def test_retention_not_installed_is_silent():
    """protects=installing this server_health.py before the retention job sends no mail; fails_when=a missing
    status file or schema mails every 15 minutes before gate G2."""
    assert _retention(status=None, catalog=_catalog(schema=False), age=None) == []
    # schema created (G2) but the job not yet run, before automatic mode: still nothing to report
    assert _retention(status=None, catalog=_catalog(), age=None) == []


def test_retention_healthy_is_silent():
    """protects=a normal week mails nothing, also with a copy, a swap and their change logs under way;
    fails_when=the check cries wolf and gets ignored; no_claim=SKIP, NOOP and DRYRUN, which are normal."""
    catalog = _catalog(retired=("OBS_20261222_retired_20270105",), stage=("OBS_20261229_keep", "OBS_OLD_undone_20270110"),
                       runs=(_run("OBS_20261222", "swapped", 7 * 24, 7 * 24), _run("OBS_20261229", "copying", 2),
                             _run("OBS_20261215", "dropped", 30 * 24, 22 * 24)),
                       triggers=("OBS_20261222", "OBS_20261229"))
    assert _retention(catalog=catalog) == []
    for result in ("SKIP", "NOOP", "DRYRUN"):
        assert _retention(status={**OK_STATUS, "result": result}, catalog=catalog, auto_on=True) == []


def test_retention_fail_and_stop_are_reported():
    """protects=a FAIL or STOP, and a FAIL that only SKIPs have followed, reach the mail with the job's message;
    fails_when=the job stops for a classifier disagreement or a wrong keep list and nobody hears of it."""
    failed = _retention(status={**OK_STATUS, "result": "FAIL", "command": "swap", "slice": "OBS_20261222",
                                "message": "x" * 500})
    assert failed == ["retention: frost-retention failed (swap OBS_20261222): " + "x" * 200]
    assert _retention(status={**OK_STATUS, "result": "STOP", "command": "copy", "slice": None,
                              "message": "classifiers disagree"}) == [
        "retention: frost-retention stopped (copy): classifiers disagree"]
    assert _retention(status={**OK_STATUS, "result": "SKIP", "unresolved": [
            {"fail": "keep list changed", "slice": None, "command": None}]}) == [
        "retention: frost-retention failed or stopped and no run of that week has cleared it since: "
        "keep list changed"]


def test_retention_forgotten_retired_slices_are_reported():
    """protects=a retired slice nobody dropped (up to 52 GB held) is named after 15 days; fails_when=the phase 4
    drop is forgotten and the disk fills; a table not named by the job is not ignored."""
    # NOW is 2027-01-12 09:30Z: 2026-12-28 is 15 whole days ago, 2026-12-27 is 16. A week swapped by hand on
    # Mon 12-28 after 09:45 is under 8 days old at the 01-05 run and is dropped at 01-12 09:45 (review H4)
    assert _retention(catalog=_catalog(retired=("OBS_OLD_retired_20261229", "OBS_20261214_retired_20261228"))) == []
    assert _retention(catalog=_catalog(retired=("OBS_OLD_retired_20261227", "OBS_20261208_retired_20261222"))) == [
        "retention: retired slice OBS_OLD_retired_20261227 is 16 days old (limit 15; not dropped)",
        "retention: retired slice OBS_20261208_retired_20261222 is 21 days old (limit 15; not dropped)",
    ]
    assert _retention(catalog=_catalog(retired=("OBS_OLD", "OBS_OLD_retired_20261399"))) == [
        "retention: obs_retired holds OBS_OLD, not named <slice>_retired_<YYYYMMDD>",
        "retention: obs_retired holds OBS_OLD_retired_20261399, not named <slice>_retired_<YYYYMMDD>",
    ]


def test_retention_stuck_copies_and_leftover_keepers_are_reported():
    """protects=a copy that never reached its swap, and a keeper or undone slice left in obs_stage, are named;
    fails_when=obs_stage holds a 50 GB keeper for weeks (it is in no backup) and nobody notices."""
    assert _retention(catalog=_catalog(stage=("OBS_OLD_keep",), runs=(_run("OBS_OLD", "copied", 71),))) == []
    assert _retention(catalog=_catalog(stage=("OBS_OLD_keep",), runs=(_run("OBS_OLD", "copied", 73),))) == [
        "retention: OBS_OLD has been copied for 73 h since its copy began (limit 72)"]
    assert _retention(catalog=_catalog(runs=(_run("OBS_OLD", "copying", 30),))) == [
        "retention: OBS_OLD has been copying for 30 h since its copy began (limit 24)"]
    assert _retention(catalog=_catalog(runs=(_run("OBS_OLD", "swapped", 30, 29),))) == []
    leftovers = _retention(catalog=_catalog(
        stage=("OBS_OLD_keep", "OBS_20261222_keep", "scratch", "OBS_20261229_undone_20261228", "OBS_X_undone_soon"),
        runs=(_run("OBS_OLD", "swapped", 30, 29), _run("OBS_20261229", "undone", 400))))
    assert leftovers == [
        "retention: obs_stage holds OBS_OLD_keep with no copy under way (left behind)",
        "retention: obs_stage holds OBS_20261222_keep with no copy under way (left behind)",
        "retention: obs_stage holds scratch with no copy under way (left behind)",
        "retention: obs_stage holds OBS_20261229_undone_20261228, 15 days old (limit 14)",
        "retention: obs_stage holds OBS_X_undone_soon, of unknown age (limit 14)",
    ]


def test_retention_change_log_triggers_are_reported():
    """protects=a retention_log trigger that outlives its slice's phase 4, or belongs to no copy or swap, is named;
    fails_when=every insert into a slice keeps writing to geo_retention.changed for ever."""
    swapped = _run("OBS_20261222", "swapped", 15 * 24, 14.5 * 24)
    assert _retention(catalog=_catalog(runs=(swapped,), triggers=("OBS_20261222",))) == [
        "retention: retention_log trigger on OBS_20261222, swapped 14.5 days ago (limit 14; old slice not dropped)"]
    assert _retention(catalog=_catalog(runs=(_run("OBS_20261222", "swapped", 14 * 24, 13.9 * 24),),
                                       triggers=("OBS_20261222",))) == []
    orphans = _retention(catalog=_catalog(runs=(_run("OBS_20261215", "dropped", 30 * 24, 22 * 24),),
                                          triggers=("OBS_20261215", "OBS_20261229")))
    assert orphans == [
        "retention: retention_log trigger on OBS_20261215, which has no copy or swap under way",
        "retention: retention_log trigger on OBS_20261229, which has no copy or swap under way",
    ]


def test_retention_a_bad_or_missing_per_source_check_after_a_swap_is_reported():
    """protects=a swapped week whose per-source check failed, or never ran, is seen before the drop;
    fails_when=health ignores runs.counts.compare and the only alarm is the drop's STOP a week later."""
    def swapped(compare: str | None, hours: float) -> dict[str, Any]:
        return dict(_run("OBS_20261222", "swapped", started_h=hours + 1, swapped_h=hours), compare=compare)

    assert _retention(catalog=_catalog(runs=(swapped("ok", 30),))) == []
    assert _retention(catalog=_catalog(runs=(swapped("none", 2),))) == []  # the refresh may still run
    late = _retention(catalog=_catalog(runs=(swapped("none", 7),)))
    assert len(late) == 1 and "no per-source check" in late[0] and "refresh --slice OBS_20261222" in late[0]
    bad = _retention(catalog=_catalog(runs=(swapped("bad", 1),)))
    assert len(bad) == 1 and "per-source check of OBS_20261222 failed" in bad[0]
    dropped = dict(swapped("bad", 300), state="dropped")
    assert _retention(catalog=_catalog(runs=(dropped,))) == []


def test_retention_an_unresolved_failure_names_its_week():
    """protects=a failure of each week stays visible while other weeks succeed; fails_when=the slice is lost or one
    week's failure replaces another's (review H1)."""
    status = dict(OK_STATUS, unresolved=[
        {"fail": "STOP: sync is fail", "slice": "OBS_20261222", "command": "drop"},
        {"fail": "FAIL: undo failed", "slice": "OBS_20261229", "command": "undo"}])
    found = _retention(status=status)
    assert len(found) == 2
    assert "of OBS_20261222 (drop)" in found[0] and "sync is fail" in found[0]
    assert "of OBS_20261229 (undo)" in found[1] and "undo failed" in found[1]


def test_retention_automatic_mode_needs_progress():
    """protects=after gate G8 a job that stopped finishing runs (or never ran) is mailed within 8 days;
    fails_when=automatic retention dies quietly and SC rows pile up again; no_claim=before G8 an idle job is normal."""
    old = {**OK_STATUS, "result": "SKIP", "message": "pg_dump running", "last_progress": _iso(9 * 24)}
    assert _retention(status=old) == []
    assert _retention(status=old, auto_on=True) == [
        "retention: frost-retention has not finished a run for 9.0 days (limit 8; last: SKIP: pg_dump running)"]
    assert _retention(status={**OK_STATUS, "result": "SKIP", "last_progress": None}, auto_on=True) == [
        "retention: automatic retention is on but frost-retention has never finished a run (last: SKIP)"]
    assert _retention(status=None, age=None, auto_on=True) == [
        f"retention: automatic retention is on but frost-retention has never run (no {sh.RETENTION_STATUS})"]
    assert _retention(status=None, catalog=_catalog(schema=False), age=None, auto_on=True) == [
        f"retention: automatic retention is on but frost-retention has never run (no {sh.RETENTION_STATUS})"]
    assert _retention(status={**OK_STATUS, "last_progress": _iso(10 * 24)}, age=10 * 24, auto_on=True) == [
        "retention: frost-retention last ran 10.0 days ago (limit 8)",
        "retention: frost-retention has not finished a run for 10.0 days (limit 8; last: OK: m)"]
    assert _retention(status={**OK_STATUS, "result": "SKIP", "last_progress": "yesterday"}, auto_on=True) == [
        "retention: frost-retention status has an unreadable time: yesterday"]


@pytest.mark.parametrize(("conf", "expected"), [
    ("", False),
    ("retention_execute=on\n", True),
    ("  retention_execute = on   # since G8\n", True),
    ("# retention_execute=on\n", False),
    ("retention_execute=off\n", False),
    ("retention_execute=on\nretention_execute=off\n", False),
    ("other=on\nretention_execute=yes\n", False),
])
def test_retention_auto_on(conf: str, expected: bool):
    """protects=automatic mode is read only from an uncommented retention_execute=on; fails_when=a commented or
    other line switches the 8-day rule on (mail every 15 min) or off (a dead job unseen)."""
    assert sh.retention_auto_on(conf) is expected


def test_retention_query_is_read_only():
    """protects=the health check never writes to FROST's database and reads only the catalog and geo_retention;
    fails_when=an edit adds a write or a scan of OBSERVATIONS to a query that runs every 15 minutes."""
    words = set(sh.RETENTION_QUERY.lower().replace("(", " ").replace(")", " ").replace(",", " ").split())
    assert not words & {"insert", "update", "delete", "create", "drop", "alter", "truncate", "grant", "revoke"}
    assert "observations" not in sh.RETENTION_QUERY.lower() and sh.RETENTION_QUERY.count(";") == 1


def test_retention_check_runs_on_the_frost_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """protects=the frost role reads the status file, the conf and the catalog and reports what it finds;
    fails_when=the check is never wired in, or the conf is ignored."""
    monkeypatch.setattr(sh.shutil, "disk_usage", lambda path: type("U", (), {"free": int(100e9)})())
    monkeypatch.setattr(sh, "run", lambda *cmd: "1")
    monkeypatch.setattr(sh, "STATE_FILE", tmp_path / "state")
    monkeypatch.setattr(sh, "container_problems", lambda role, listing: [])
    monkeypatch.setattr(sh, "partition_problems", lambda *args, **kwargs: [])
    monkeypatch.setattr(sh.subprocess, "run", lambda command, **kw: sh.subprocess.CompletedProcess(command, 0, "", ""))
    monkeypatch.setattr(sh, "RETENTION_STATUS", tmp_path / "retention.json")
    monkeypatch.setattr(sh, "UPKEEP_CONF", tmp_path / "frost-upkeep.conf")
    monkeypatch.setattr(sh.time, "time", lambda: NOW)
    monkeypatch.setattr(sh, "run_sql", lambda sql: _catalog() if sql == sh.RETENTION_QUERY else "[]")
    assert sh.problems("frost")[0] == []
    (tmp_path / "frost-upkeep.conf").write_text("retention_execute=on\n")
    assert sh.problems("frost")[0] == [
        f"retention: automatic retention is on but frost-retention has never run (no {tmp_path / 'retention.json'})"]
    (tmp_path / "retention.json").write_text(json.dumps({**OK_STATUS, "result": "FAIL", "message": "boom"}))
    os.utime(tmp_path / "retention.json", (NOW, NOW))
    assert sh.problems("frost")[0] == ["retention: frost-retention failed (report): boom"]


# ---- keep-list sync on server 1 (plan section 5) ----

def _sync(tmp_path: Path, body: str | None, age_hours: float = 2.0) -> list[str]:
    cron, status = tmp_path / "frost-keeplist-sync", tmp_path / "sync.json"
    cron.write_text("0 9 * * * root /usr/local/sbin/frost-keeplist-sync\n")
    if body is not None:
        status.write_text(body)
        os.utime(status, (NOW - age_hours * H, NOW - age_hours * H))
    return sh.keeplist_problems(NOW, cron, status)


def test_keeplist_not_installed_is_silent(tmp_path: Path):
    """protects=a host without the sync does not mail; fails_when=every connector run reports the keep list."""
    assert sh.keeplist_problems(NOW, tmp_path / "absent", tmp_path / "absent.json") == []


def test_keeplist_healthy_is_silent(tmp_path: Path):
    """protects=a daily sync that passes mails nothing; fails_when=the check cries wolf."""
    assert _sync(tmp_path, json.dumps({"time": _iso(2), "result": "OK", "message": "12 stations"}), 35.0) == []


def test_keeplist_problems_are_reported(tmp_path: Path):
    """protects=a sync that failed, stopped, never ran or cannot be read is mailed; fails_when=a failed identity
    check silently stops retention, or an old keep list is trusted."""
    status = tmp_path / "sync.json"
    assert _sync(tmp_path, None) == [f"keeplist: the keep-list sync is installed but has never run (no {status})"]
    assert _sync(tmp_path, "{not json") == [f"keeplist: sync status {status} is unreadable"]
    assert _sync(tmp_path, "[1]") == [f"keeplist: sync status {status} is unreadable"]
    assert _sync(tmp_path, json.dumps({"result": "FAIL", "message": "y" * 300})) == [
        "keeplist: the keep-list sync ended FAIL: " + "y" * 200]
    assert _sync(tmp_path, json.dumps({"result": "OK", "message": "m"}), 37.0) == [
        "keeplist: the keep-list sync last ran 37 h ago (limit 36)"]


def test_keeplist_skip_is_fine_while_the_last_ok_is_recent(tmp_path: Path):
    """protects=a SKIP (backup hours) mails nothing while the last OK is under 36 h old, and the
    age of the last OK, not of the file, decides; fails_when=every manual run in the backup hours
    mails, or a string of SKIPs hides a keep list that stopped being refreshed."""
    status = tmp_path / "sync.json"
    assert _sync(tmp_path, json.dumps({"result": "SKIP", "message": "m", "last_ok": _iso(20)})) == []
    assert _sync(tmp_path, json.dumps({"result": "SKIP", "message": "m", "last_ok": _iso(40)})) == [
        "keeplist: the keep-list sync last ended OK 40 h ago (limit 36; last: SKIP)"]
    assert _sync(tmp_path, json.dumps({"result": "SKIP", "message": "m"})) == [
        "keeplist: the keep-list sync has never ended OK (last: SKIP)"]
    assert _sync(tmp_path, json.dumps({"result": "FAIL", "message": "x", "last_ok": _iso(40)})) == [
        "keeplist: the keep-list sync ended FAIL: x",
        "keeplist: the keep-list sync last ended OK 40 h ago (limit 36; last: FAIL)"]
    assert _sync(tmp_path, json.dumps({"result": "SKIP", "message": "m", "last_ok": "soon"})) == [
        f"keeplist: sync status {status} has an unreadable last_ok"]


def test_keeplist_check_runs_on_the_connector_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """protects=the connector role runs the keep-list check; fails_when=it is never wired in."""
    monkeypatch.setattr(sh.shutil, "disk_usage", lambda path: type("U", (), {"free": int(100e9)})())
    monkeypatch.setattr(sh, "run", lambda *cmd: "")
    monkeypatch.setattr(sh, "container_problems", lambda role, listing: [])
    monkeypatch.setattr(sh, "fetch_json", lambda url: GOOD if url.endswith("/health") else _fresh())
    monkeypatch.setattr(sh, "backup_problems", lambda now: [])
    monkeypatch.setattr(sh, "offsite_problems", lambda now: [])
    monkeypatch.setattr(sh, "KEEPLIST_CRON", tmp_path / "frost-keeplist-sync")
    monkeypatch.setattr(sh, "KEEPLIST_STATUS", tmp_path / "sync.json")
    assert sh.problems("connector")[0] == []
    (tmp_path / "frost-keeplist-sync").write_text("x\n")
    assert sh.problems("connector")[0] == [
        f"keeplist: the keep-list sync is installed but has never run (no {tmp_path / 'sync.json'})"]
