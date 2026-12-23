"""deploy/frost/frost-partitions: which weeks it adds, the SQL it runs, and when it refuses or waits.

No database and no docker: the job's runner is replaced by a fake that answers each query. The SQL itself
was run against PostgreSQL 16 + FROST 2.8.2 under write load in deploy/frost/partition-test (README there).
"""

from __future__ import annotations

import datetime as dt
import importlib.machinery
import importlib.util
import json
import subprocess
import sys
import types
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from deploy import server_health

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "frost" / "frost-partitions"


def _load() -> types.ModuleType:
    loader = importlib.machinery.SourceFileLoader("frost_partitions", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module  # dataclasses look their module up here
    loader.exec_module(module)
    return module


fp: Any = _load()
UTC = dt.UTC


def T(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text).replace(tzinfo=UTC)


def S(name: str, lower: str | None, upper: str | None, **kw: Any) -> Any:
    return fp.Slice(name, T(lower) if lower else None, T(upper) if upper else None, **kw)


def production(future_from: str = "2027-01-19") -> list[Any]:
    """The layout on server 2 since 2026-12-15, with OBS_FUTURE from ``future_from``."""
    weeks = []
    w = T("2026-12-22")
    while w < T(future_from):
        weeks.append(fp.Slice(fp.slice_name(w), w, w + fp.WEEK))
        w += fp.WEEK
    return [S("OBS_OLD", None, "2026-12-22"), *weeks, S("OBS_FUTURE", future_from, None)]


# ---------------------------------------------------------------- catalog and layout


def test_catalog_query_matches_the_health_check():
    """protects=the job and the health check read the catalog the same way; fails_when=one is edited alone and
    they disagree about where the slices end."""
    assert fp.CATALOG_QUERY == server_health.PARTITION_QUERY


def test_parse_catalog_reads_epochs_and_open_ends():
    """protects=bounds come from epoch seconds and None stands for MINVALUE/MAXVALUE; fails_when=a bound shifts
    by a time zone or an open end turns into a date."""
    text = json.dumps([
        {"name": "OBS_OLD", "is_default": False, "lower": None, "upper": "1797897600.000000", "pkey": True, "leaf": True},
        {"name": "OBS_FUTURE", "is_default": False, "lower": 1797897600, "upper": None, "pkey": False, "leaf": True},
    ])
    old, future = fp.parse_catalog(text)
    assert old == S("OBS_OLD", None, "2026-12-22")
    assert future == S("OBS_FUTURE", "2026-12-22", None, pkey=False)
    assert fp.parse_catalog("") == []


def test_production_layout_is_accepted():
    """protects=the layout on server 2 passes; fails_when=the job refuses the database it was built for."""
    assert fp.check_layout(production()) == S("OBS_FUTURE", "2027-01-19", None)
    closed = [S("OBS_OLD", None, "2026-12-22"), S("OBS_20261222_20270105", "2026-12-22", "2027-01-05"),
              S("OBS_20270105", "2027-01-05", "2027-01-12"), S("OBS_FUTURE", "2027-01-12", None)]
    assert fp.check_layout(closed).name == "OBS_FUTURE"  # a closed multi-week slice (plan 3.4)


def _bad(slices: list[Any]) -> str:
    with pytest.raises(fp.LayoutError) as err:
        fp.check_layout(slices)
    return str(err.value)


def test_unexpected_layouts_are_refused():
    """protects=the job stops on anything it does not know, and says what; fails_when=it drops or creates
    tables in a layout someone changed by hand."""
    base = production()
    assert "no partitions" in _bad([])
    assert "DEFAULT" in _bad([*base[:-1], S("OBS_FUTURE", "2027-01-19", None, is_default=True)])
    assert "2 partitions reach MAXVALUE" in _bad([*base, S("OBS_X", "2030-01-01", None)])
    assert "named OBS_OLD" in _bad([S("OBS_ANCIENT", None, "2026-12-22"), *base[1:]])
    assert "gap or overlap between OBS_20261222 and OBS_20270105" in _bad([base[0], base[1], *base[3:]])
    renamed = [*base[:2], S("OBS_20261230", "2026-12-29", "2027-01-05"), *base[3:]]
    assert "OBS_20261230 does not match its bounds 2026-12-29..2027-01-05" in _bad(renamed)
    assert "not OBS_FUTURE" in _bad([*base[:-1], S("OBS_REST", "2027-01-19", None)])
    off_grid = [*base[:-2], S("OBS_20270112", "2027-01-12", "2027-01-20"), S("OBS_FUTURE", "2027-01-20", None)]
    assert "whole number of weeks" in _bad(off_grid)


# ---------------------------------------------------------------- how many weeks


def test_first_run_on_2027_01_12_adds_six_weeks():
    """protects=G1 adds 01-19..02-23 and moves OBS_FUTURE to 03-02 (plan section 9); fails_when=it adds a
    different set, or more than MAX_WEEKS_PER_RUN at once."""
    plan = fp.plan_weeks(production()[-1], T("2027-01-12 09:30"))
    assert [fp.slice_name(w) for w in plan.new_weeks] == [
        "OBS_20270119", "OBS_20270126", "OBS_20270202", "OBS_20270209", "OBS_20270216", "OBS_20270223"]
    assert plan.new_future == T("2027-03-02")


def test_nothing_to_do_while_42_days_are_ready():
    """protects=on most days the job does nothing; fails_when=it takes locks every day for no reason."""
    future = S("OBS_FUTURE", "2027-03-02", None)
    assert fp.plan_weeks(future, T("2027-01-18 09:30")).new_weeks == ()  # 42.6 days ready
    assert len(fp.plan_weeks(future, T("2027-01-19 09:30")).new_weeks) == 5  # 41.6: top up
    assert fp.plan_weeks(future, T("2027-01-12 09:30")).new_weeks == ()


def test_steady_state_top_up_adds_five_weeks_to_reach_70_days():
    """protects=a normal top-up reaches the 70-day target (D8) in one transaction; fails_when=it adds one week
    a day (locks daily) or overshoots."""
    plan = fp.plan_weeks(S("OBS_FUTURE", "2027-03-02", None), T("2027-01-20 09:30"))
    assert len(plan.new_weeks) == 5 and plan.new_weeks[0] == T("2027-03-02")
    assert (plan.new_future - T("2027-01-20 09:30")).days == 75


# ---------------------------------------------------------------- the transaction


def test_topup_sql_locks_first_then_drops_and_creates():
    """protects=the order measured safe in test 5: DATASTREAMS and FEATURES in SHARE ROW EXCLUSIVE, then
    OBSERVATIONS, then OBS_FUTURE (the one slice the DDL touches), all before any DDL; one transaction; bounds re-checked under the lock; fails_when=a DDL
    statement waits for a lock while holding others (writers stall) or the job drops a non-empty OBS_FUTURE."""
    sql = fp.topup_sql(fp.plan_weeks(production()[-1], T("2027-01-12 09:30")))
    lines = sql.splitlines()
    i_ds = sql.index("""array['public."DATASTREAMS"', 'share row exclusive']""")
    i_feat = sql.index("""array['public."FEATURES"', 'share row exclusive']""")
    i_obs = sql.index("""array['public."OBSERVATIONS"', 'access exclusive']""")
    i_fut = sql.index("""array['public."OBS_FUTURE"', 'access exclusive']] loop""")
    i_check = sql.index("do $check$")
    i_drop = sql.index('drop table public."OBS_FUTURE";')
    i_create = sql.index("create table")
    assert i_ds < i_feat < i_obs < i_fut < i_check < i_drop < i_create
    assert lines[:2] == ["\\set ON_ERROR_STOP on", "\\set VERBOSITY verbose"]
    assert sql.count("begin;") == 1 and lines[-1] == "commit;"
    # ONLY: the parent alone, never each slice in turn (an autovacuum on OBS_OLD would stall writers)
    assert "execute format('lock table only %s in %s mode', step[1], step[2]);" in sql
    assert "set deadlock_timeout = '50ms';" in lines
    assert "<> 'FOR VALUES FROM (''2027-01-19 00:00:00+00'') TO (MAXVALUE)' then" in sql
    assert ('create table public."OBS_20270119" partition of public."OBSERVATIONS" '
            "for values from ('2027-01-19 00:00:00+00') to ('2027-01-26 00:00:00+00');") in lines
    assert ('create table public."OBS_FUTURE" partition of public."OBSERVATIONS" '
            "for values from ('2027-03-02 00:00:00+00') to (maxvalue);") in lines
    assert sql.count('add primary key ("ID");') == 7 and sql.count('("FEATURE_ID");') == 7
    assert "do $assert$" in sql


def test_identifiers_are_whitelisted():
    """protects=only names of the form OBS_* reach the SQL; fails_when=a catalog name with a quote is
    interpolated into DDL."""
    assert fp._q("OBS_20270119") == 'public."OBS_20270119"'
    for name in ('OBS_X"; drop table x; --', "DATASTREAMS", "obs_20270119"):
        with pytest.raises(ValueError):
            fp._q(name)
    with pytest.raises(ValueError):
        fp.topup_sql(fp.Plan(production()[-1], T("2027-01-19"), ()))


# ---------------------------------------------------------------- small helpers


def test_sqlstate_is_read_from_verbose_errors():
    """protects=retries are decided by SQLSTATE; fails_when=a lock timeout is treated as final, or a real error
    retried."""
    assert fp.sqlstate("psql:<stdin>:34: ERROR:  55P03: lock on x not granted") == "55P03"
    assert fp.sqlstate("ERROR:  40P01: deadlock detected\nDETAIL: ...") == "40P01"
    assert fp.sqlstate("psql: error: connection refused") is None


VERBOSE_DEADLOCK = """psql:<stdin>:34: ERROR:  40P01: deadlock detected
DETAIL:  Process 4711 waits for AccessExclusiveLock on relation 16502 of database 16384; blocked by process 4712.
Process 4712 waits for RowExclusiveLock on relation 16410 of database 16384; blocked by process 4711.
HINT:  See server log for query details.
CONTEXT:  SQL statement "lock table only public."OBSERVATIONS" in access exclusive mode"
PL/pgSQL function inline_code_block line 15 at EXECUTE
LOCATION:  DeadLockReport, deadlock.c:1135
"""


def test_error_text_keeps_the_error_line():
    """protects=the mailed message starts with the SQLSTATE and the error; fails_when=VERBOSITY verbose's
    CONTEXT and LOCATION push the ERROR line out of the cut (a 40P01 is longer than the old 400 characters)."""
    text = fp.error_text(VERBOSE_DEADLOCK)
    assert text.startswith("psql:<stdin>:34: ERROR: 40P01: deadlock detected | DETAIL: Process 4711 waits")
    assert "LOCATION" not in text and "CONTEXT" not in text and len(text) <= 500
    assert fp.error_text("Error response from daemon: No such container: db\n") == (
        "Error response from daemon: No such container: db")


@pytest.mark.parametrize(("clock", "quiet"), [("02:44", False), ("02:45", True), ("06:29", True), ("06:30", False),
                                               ("09:30", False)])
def test_quiet_hours_belong_to_the_backups(clock: str, quiet: bool):
    """protects=no DDL during 02:45-06:30 UTC (meta and full dumps); fails_when=the job meets a pg_dump."""
    assert fp.in_quiet_hours(T(f"2027-01-12 {clock}")) is quiet


def test_frost_ready():
    """protects=no DDL while FROST is down, unhealthy or freshly started (Liquibase); fails_when=the job
    races Liquibase on boot."""
    now = T("2027-01-12 09:30")
    assert fp.frost_ready("true|healthy|2027-01-12T09:00:00.123456789Z\n", now) is None
    assert fp.frost_ready("true|none|2027-01-12T09:00:00Z", now) is None
    assert "less than 10 minutes" in fp.frost_ready("true|healthy|2027-01-12T09:25:00.5Z", now)
    assert fp.frost_ready("false|healthy|2027-01-12T09:00:00Z", now) == "FROST is not running"
    assert fp.frost_ready("true|unhealthy|2027-01-12T09:00:00Z", now) == "FROST is unhealthy"
    assert "cannot read" in fp.frost_ready("garbage", now)


# ---------------------------------------------------------------- retries


class FakeRun:
    """Answers psql and docker the way the server would; records what was run."""

    def __init__(self, topup_errors: Sequence[Any] = (), future_rows: bool = False, catalog_after: str | None = None,
                 pg_dump: int = 0, frost: str = "true|healthy|2000-01-01T00:00:00Z") -> None:
        self.topup_errors = list(topup_errors)
        self.future_rows = future_rows
        self.catalog_after = catalog_after
        self.pg_dump = pg_dump
        self.frost = frost
        self.calls: list[tuple[list[str], str]] = []
        self.committed = False

    def __call__(self, command: Sequence[str], stdin: str) -> subprocess.CompletedProcess[str]:
        command = list(command)
        self.calls.append((command, stdin))

        def ok(out: str) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(command, 0, out, "")

        if command[:2] == ["docker", "inspect"]:
            return ok(self.frost + "\n")
        assert command == fp.psql_command(command[3]), command
        if stdin == fp.CATALOG_QUERY:
            if self.committed:
                return ok(self.catalog_after or _catalog(production("2027-03-02")))
            return ok(_catalog(production()))
        if stdin == fp.PRECHECK_QUERY:
            return ok(json.dumps({"pg_dump": self.pg_dump, "liquibase_table": True, "now": 0}))
        if stdin == fp.LIQUIBASE_QUERY:
            return ok("f")
        if "from only public.\"OBS_FUTURE\" limit 1);" in stdin and "begin;" not in stdin:
            return ok("t" if self.future_rows else "f")
        assert "begin;" in stdin and stdin.rstrip().endswith("commit;")
        if self.topup_errors:
            error = self.topup_errors.pop(0)
            if isinstance(error, BaseException):
                raise error
            if isinstance(error, tuple):  # (exit code, stderr, committed anyway)
                self.committed = error[2]
                return subprocess.CompletedProcess(command, error[0], "", error[1])
            return subprocess.CompletedProcess(command, 3, "", error)
        self.committed = True
        return ok("")

    @property
    def topups(self) -> int:
        return sum("begin;" in stdin for _cmd, stdin in self.calls)


def _catalog(slices: list[Any]) -> str:
    def epoch(t: dt.datetime | None) -> float | None:
        return None if t is None else t.timestamp()

    return json.dumps([{"name": s.name, "is_default": s.is_default, "lower": epoch(s.lower), "upper": epoch(s.upper),
                        "pkey": s.pkey, "leaf": s.leaf} for s in slices])


LOCKED = "psql:<stdin>:34: ERROR:  55P03: lock on public.\"DATASTREAMS\" not granted in 3000 ms; held by: pid 7"
DEADLOCK = "psql:<stdin>:34: ERROR:  40P01: deadlock detected"
SYNTAX = "psql:<stdin>:45: ERROR:  42601: syntax error at or near \"2027\""


def _plan() -> Any:
    return fp.plan_weeks(production()[-1], T("2027-01-12 09:30"))


def test_lock_and_deadlock_failures_are_retried():
    """protects=losing a lock wait or a deadlock to FROST's writers means wait a minute and try again (plan 3.2);
    fails_when=the job gives up on the first busy moment, or never stops retrying."""
    run, sleeps = FakeRun([LOCKED, VERBOSE_DEADLOCK]), []
    assert fp.execute_topup(_plan(), "db", run, sleeps.append) == (True, 3, "", False)
    assert sleeps == [60, 60]

    run, sleeps = FakeRun([LOCKED] * 3), []
    ok, used, err, rolled_back = fp.execute_topup(_plan(), "db", run, sleeps.append, tries=3)
    assert (ok, used, sleeps, rolled_back) == (False, 3, [60, 60], True) and "55P03" in err


def test_other_failures_are_not_retried():
    """protects=a real error stops at once; fails_when=a broken statement is run ten times."""
    run, sleeps = FakeRun([SYNTAX]), []
    ok, used, err, rolled_back = fp.execute_topup(_plan(), "db", run, sleeps.append)
    assert (ok, used, sleeps, rolled_back) == (False, 1, [], True) and "42601" in err


@pytest.mark.parametrize("error", [
    (2, "psql: error: server closed the connection unexpectedly", False),
    (137, "", False),
    (3, "psql:<stdin>:3: FATAL: terminating connection", False),  # exit 3, but no SQLSTATE read
    subprocess.TimeoutExpired(["docker"], 120),
    FileNotFoundError("docker"),
])
def test_unclear_failures_claim_no_rollback(error: Any):
    """protects=only a SQL error with a SQLSTATE counts as rolled back; fails_when=a lost connection (perhaps
    during COMMIT), a killed docker exec or a timeout is reported as "nothing changed", or crashes the job."""
    run, sleeps = FakeRun([error]), []
    ok, used, _err, rolled_back = fp.execute_topup(_plan(), "db", run, sleeps.append)
    assert (ok, used, rolled_back, sleeps) == (False, 1, False, [])


# ---------------------------------------------------------------- the whole run


@pytest.fixture
def job(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    fcntl = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=lambda f, flags: None)
    monkeypatch.setitem(sys.modules, "fcntl", fcntl)  # the real one is Unix-only
    monkeypatch.setattr(fp.time, "sleep", lambda s: None)
    status = tmp_path / "state" / "partitions.json"

    def run(fake: FakeRun, *args: str) -> tuple[int, dict[str, Any] | None]:
        monkeypatch.setattr(fp, "_run", fake)
        code = fp.main(["--status-file", str(status), "--lock-file", str(tmp_path / "lock"), *args])
        return code, json.loads(status.read_text()) if status.exists() else None

    return run


def test_dry_run_changes_nothing(job: Any, capsys: pytest.CaptureFixture[str]):
    """protects=without --execute nothing but reads runs (D7), it prints what would happen, and it leaves the
    status file alone; fails_when=a dry run takes locks or creates tables, or a person looking after a FAIL
    overwrites it with DRYRUN and so silences the health check's mail."""
    code, status = job(FakeRun([LOCKED] * fp.TRIES), "--execute", "--now", "2027-01-12T09:30Z")
    assert code == 1 and status is not None and status["result"] == "FAIL"
    fake = FakeRun()
    code, after = job(fake, "--now", "2027-01-12T09:30Z")
    assert code == 0 and fake.topups == 0 and after == status
    out = capsys.readouterr().out
    assert "DRYRUN: add OBS_20270119, " in out and "(6.6 days ready now, 48.6 after)" in out
    # a dry run that finds a FAIL still exits 1, and still leaves the file alone
    code, after = job(FakeRun(future_rows=True), "--now", "2027-01-12T09:30Z")
    assert code == 1 and after == status and "FAIL: OBS_FUTURE holds rows" in capsys.readouterr().out


def test_execute_adds_the_weeks_and_checks_the_result(job: Any):
    """protects=--execute runs one transaction and then verifies the new layout from the catalog; fails_when=it
    reports OK on the transaction's word alone."""
    fake = FakeRun()
    code, status = job(fake, "--execute", "--now", "2027-01-12T09:30Z")
    assert code == 0 and status["result"] == "OK" and fake.topups == 1
    assert status["added"][-1] == "OBS_20270223" and status["days_ready"] == 48.6

    wrong = FakeRun(catalog_after=_catalog(production("2027-02-23")))
    code, status = job(wrong, "--execute", "--now", "2027-01-12T09:30Z")
    assert code == 1 and status["result"] == "FAIL"
    assert status["message"].startswith("committed; OBS_FUTURE starts 2027-02-23 at the check, not 2027-03-02")


def test_an_unclear_end_is_settled_from_the_catalog(job: Any):
    """protects=when psql ends without a SQL error (connection lost, docker killed), the catalog decides
    what happened; fails_when=a commit that did happen is reported as FAIL "nothing changed", or one that did
    not is reported OK."""
    lost = "psql: error: server closed the connection unexpectedly"
    code, status = job(FakeRun([(2, lost, True)]), "--execute", "--now", "2027-01-12T09:30Z")
    assert code == 0 and status["result"] == "OK" and status["days_ready"] == 48.6
    assert status["unclear"].startswith("exit 2: psql: error: server closed")

    code, status = job(FakeRun([(2, lost, False)]), "--execute", "--now", "2027-01-12T09:30Z")
    assert code == 1 and status["result"] == "FAIL" and "nothing changed" not in status["message"]
    assert status["message"].startswith("try 1 ended unclearly (exit 2: psql: error: server closed")
    assert "OBS_FUTURE starts 2027-01-19 at the check, not 2027-03-02" in status["message"]
    assert status["message"].endswith("a psql still running may yet commit, the next run will tell")


def test_noop_when_enough_is_ready(job: Any):
    """protects=an ordinary day reads the catalog and stops; fails_when=it runs pre-checks or DDL anyway."""
    fake = FakeRun()
    code, status = job(fake, "--execute", "--now", "2026-12-01T09:30Z")
    assert code == 0 and status["result"] == "NOOP" and len(fake.calls) == 1


def test_rows_in_obs_future_stop_the_job(job: Any):
    """protects=a full OBS_FUTURE is left for a person (plan 3.4: its rows must move, not be dropped);
    fails_when=the job drops it, or reports anything but FAIL (exit 1, mailed by the health check)."""
    fake = FakeRun(future_rows=True)
    code, status = job(fake, "--execute", "--now", "2027-01-12T09:30Z")
    assert code == 1 and status["result"] == "FAIL" and "OBS_FUTURE holds rows" in status["message"]
    assert fake.topups == 0


@pytest.mark.parametrize(("fake", "why"), [
    (FakeRun(pg_dump=1), "pg_dump"),
    (FakeRun(frost="true|starting|2000-01-01T00:00:00Z"), "FROST is starting"),
    (FakeRun(frost="false|none|2000-01-01T00:00:00Z"), "FROST is not running"),
])
def test_execute_waits_for_backups_and_frost(job: Any, fake: FakeRun, why: str):
    """protects=no DDL while a dump runs or FROST is not up and settled; fails_when=the job blocks a backup or
    races Liquibase."""
    code, status = job(fake, "--execute", "--now", "2027-01-12T09:30Z")
    assert code == 0 and status["result"] == "SKIP" and why in status["message"] and fake.topups == 0


def test_quiet_hours_skip_before_touching_the_database(job: Any):
    """protects=02:45-06:30 UTC nothing runs at all; fails_when=even the catalog read meets a dump."""
    fake = FakeRun()
    code, status = job(fake, "--execute", "--now", "2027-01-12T03:00Z")
    assert code == 0 and status["result"] == "SKIP" and fake.calls == []


def test_lock_retries_then_fail(job: Any):
    """protects=a run that never gets its locks ends FAIL with the holders named, having changed nothing;
    fails_when=it silently gives up or reports OK."""
    fake = FakeRun([LOCKED] * fp.TRIES)
    code, status = job(fake, "--execute", "--now", "2027-01-12T09:30Z")
    assert code == 1 and status["result"] == "FAIL" and status["tries"] == fp.TRIES
    assert "held by: pid 7" in status["message"] and not fake.committed


def test_status_carries_progress_and_unresolved_failures():
    """protects=a SKIP neither hides an earlier FAIL nor looks like progress; fails_when=a job that fails once and
    then skips every day (a stuck Liquibase lock, a long pg_dump) stays silent until the 21-day warning."""
    clock = lambda: T("2027-01-12 09:31")  # noqa: E731
    first = fp.carry_forward({"result": "SKIP", "message": "pg_dump"}, {}, clock)
    assert first["first_run"] == "2027-01-12T09:31:00+00:00" and first["last_progress"] is None
    ok = fp.carry_forward({"result": "NOOP", "message": "m"}, {"unresolved_fail": "old", "first_run": "f"}, clock)
    assert ok["last_progress"] == "2027-01-12T09:31:00+00:00" and "unresolved_fail" not in ok
    assert ok["first_run"] == "f"  # kept from the first status ever written
    fail = fp.carry_forward({"result": "FAIL", "message": "locks"}, ok, clock)
    assert fail["last_progress"] == ok["last_progress"] and "unresolved_fail" not in fail
    skip = fp.carry_forward({"result": "SKIP", "message": "pg_dump"}, fail, clock)
    assert skip["unresolved_fail"] == "locks" and skip["last_progress"] == ok["last_progress"]
    again = fp.carry_forward({"result": "SKIP", "message": "pg_dump"}, skip, clock)
    assert again["unresolved_fail"] == "locks"
    assert "unresolved_fail" not in fp.carry_forward({"result": "SKIP", "message": "x"}, ok, clock)


def test_status_file_is_carried_between_runs(job: Any):
    """protects=main() writes the carried fields; fails_when=only the helper does it and main() forgets."""
    code, status = job(FakeRun(), "--execute", "--now", "2026-12-01T09:30Z")
    assert code == 0 and status is not None and status["result"] == "NOOP" and status["last_progress"]
    code, failed = job(FakeRun([SYNTAX]), "--execute", "--now", "2027-01-12T09:30Z")
    assert code == 1 and failed is not None and failed["last_progress"] == status["last_progress"]
    code, skipped = job(FakeRun(pg_dump=1), "--execute", "--now", "2027-01-12T09:30Z")
    assert code == 0 and skipped is not None and skipped["result"] == "SKIP"
    assert "42601" in skipped["unresolved_fail"]
