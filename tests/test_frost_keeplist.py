"""deploy/frost/frost-keeplist-sync and keeplist_read.py: which links reach FROST's keep list, and when the sync
refuses.

No docker, no ssh, no database: the host script's runner is a fake that answers each command, and the reader
runs in-process against a fake psycopg2 connection. geo_retention.apply_sync itself is tested in SQL against
PostgreSQL 16 (deploy/frost/partition-test/retention_sync_test.sql on the retention branch).
"""

from __future__ import annotations

import base64
import datetime as dt
import importlib.machinery
import importlib.util
import io
import json
import re
import shlex
import subprocess
import sys
import types
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

FROST = Path(__file__).resolve().parents[1] / "deploy" / "frost"
REF = "upjxsqjnrnamsexrlkqx"
OTHER_REF = "abcdefghijklmnopqrst"
SECRET = "hunter2-s3cr3t"
POOLER_URL = f"postgresql://postgres.{REF}:{SECRET}@aws-0-eu-central-1.pooler.supabase.com:6543/postgres"
ENV = {
    "DATABASE_URL": POOLER_URL,
    "SUPABASE_URL": f"https://{REF}.supabase.co",
    "SUPABASE_SERVICE_KEY": "sb-secret-" + SECRET,
    "SMTP_PASSWORD": "mail-" + SECRET,
}
FULL_RATE = "75367,32961,40024,88723"


def _load(name: str, path: Path) -> types.ModuleType:
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


ks: Any = _load("frost_keeplist_sync", FROST / "frost-keeplist-sync")
kr: Any = _load("keeplist_read", FROST / "keeplist_read.py")


# A copy of what monitoring.sensors can hold: the 75 production rows are all the first shape.
PLATFORM = (
    "s-plat",
    "p1",
    None,
    None,
    json.dumps(
        {"frost_datastream_id": 101, "frost_thing_id": "7", "frost_source": "sensor_community", "frost_grade": "A"}
    ),
)
LEGACY_COLUMN = ("s-col", "p2", "202", "https://STA.wbd-rd.nl:443/FROST-Server/v1.1", "{}")
LEGACY_META = (
    "s-meta",
    "p3",
    None,
    None,
    json.dumps({"frost_datastream_id": "303", "frost_thing_id": 9, "frost_thing_name": "GEO_SensorCommunity 10007"}),
)
HAND_MADE = ("s-hand", "p4", None, None, json.dumps({"note": "typed in by a person"}))
BAD_ID = ("s-bad", "p5", None, None, json.dumps({"frost_datastream_id": "12a", "frost_source": "ohnics"}))
MAPPING = ("m1", "p6", "https://frost.geo-insights.nl/FROST-Server/v1.1", "SensorCommunity 10008")
BAD_MAPPING = ("m2", "p7", "https://frost.geo-insights.nl", "")


def T(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def row(**fields: Any) -> dict[str, Any]:
    return {**dict.fromkeys(kr.ROW_KEYS), **fields}


# ---------------------------------------------------------------- the reader: rows


def test_row_keys_are_the_same_on_both_sides():
    """protects=the reader and the sync agree on apply_sync's row keys; fails_when=one adds a key the other
    refuses, and every sync FAILs."""
    assert kr.ROW_KEYS == ks.ROW_KEYS


def test_platform_and_legacy_sensors_become_link_rows():
    """protects=each shape of monitoring.sensors becomes the link apply_sync checks; fails_when=a platform link
    loses its datastream or Thing id, a legacy link is taken for a platform one, or a URL keeps its scheme."""
    assert kr.sensor_row(*PLATFORM) == row(
        source="platform",
        project_id="p1",
        sensor_id="s-plat",
        ds_id=101,
        claimed_thing_id=7,
        claimed_source="sensor_community",
    )
    assert kr.sensor_row(*LEGACY_COLUMN) == row(
        source="legacy", project_id="p2", sensor_id="s-col", ds_id=202, claimed_server="sta.wbd-rd.nl"
    )
    assert kr.sensor_row(*LEGACY_META) == row(
        source="legacy",
        project_id="p3",
        sensor_id="s-meta",
        ds_id=303,
        claimed_thing_id=9,
        claimed_thing_name="GEO_SensorCommunity 10007",
    )
    # metadata 'server' counts when the column is empty; a NULL server means this server
    meta_server = ("s", "p", None, None, json.dumps({"frost_datastream_id": 5, "server": "frost.geo-insights.nl/v1.1"}))
    assert kr.sensor_row(*meta_server)["claimed_server"] == "frost.geo-insights.nl"
    assert kr.sensor_row(*HAND_MADE) is None
    assert kr.sensor_row("s", "p", None, None, None) is None


def test_mappings_are_links_by_thing_name_with_the_prefix_put_back():
    """protects=frost_project_mappings rows are sent as Thing-name links with FROST's real Thing name (the table
    stores it without GEO_); fails_when=every mapping fails as mismatch:no_thing, or a host keeps its path."""
    assert kr.mapping_row(*MAPPING[1:]) == row(
        source="legacy",
        project_id="p6",
        claimed_thing_name="GEO_SensorCommunity 10008",
        claimed_server="frost.geo-insights.nl",
    )
    assert kr.mapping_row("p", "https://x.example", "GEO_Already 1")["claimed_thing_name"] == "GEO_Already 1"


@pytest.mark.parametrize(
    "sensor",
    [
        ("s", "p", "12a", None, "{}"),  # column not a number
        ("s", "p", "5", None, json.dumps({"frost_datastream_id": 6})),  # column and metadata differ
        ("s", "p", None, None, json.dumps({"frost_source": "knmi_weather"})),  # platform link without an id
        ("s", "p", None, None, json.dumps({"frost_datastream_id": 5, "frost_source": 3})),
        ("s", "p", None, None, json.dumps({"frost_datastream_id": 5, "frost_thing_id": "x"})),
        ("s", "p", None, None, json.dumps({"frost_datastream_id": 0})),
        ("s", "p", None, None, json.dumps({"frost_datastream_id": 2**63})),  # beyond bigint
        ("s", "p", None, None, json.dumps({"frost_datastream_id": True})),
        ("s", "p", "5", "https://", "{}"),  # a URL without a host
        ("s", "p", None, None, "[1, 2]"),
        ("s", "p", None, None, "not json"),
    ],
)
def test_links_it_cannot_read_raise(sensor: tuple[Any, ...]):
    """protects=a link the reader cannot read is never guessed at; fails_when=a bad id is parsed loosely and
    points at some other datastream, or two disagreeing ids pass as one."""
    with pytest.raises(kr.Unreadable):
        kr.sensor_row(*sensor)


def test_unreadable_links_are_sent_empty_and_counted():
    """protects=an unreadable link is not dropped: it goes to apply_sync with nothing to resolve by (verdict
    mismatch:empty, so the sync FAILs) and it is counted; fails_when=a project's link silently vanishes from the
    keep list and its station's history is removed."""
    out = kr.build([PLATFORM, LEGACY_COLUMN, LEGACY_META, HAND_MADE, BAD_ID], [MAPPING, BAD_MAPPING], REF)
    assert out["counts"] == {"legacy": 4, "platform": 2, "unreadable": 2, "unlinked": 1}
    assert row(source="platform", project_id="p5", sensor_id="s-bad") in out["rows"]
    assert row(source="legacy", project_id="p7") in out["rows"]
    assert len(out["rows"]) == 6 and out["ref"] == REF and out["ref_other"] is None


# ---------------------------------------------------------------- the reader: which Supabase project


@pytest.mark.parametrize(
    ("database_url", "supabase_url", "expected"),
    [
        (POOLER_URL, None, (REF, None)),
        (f"postgresql://postgres:{SECRET}@db.{REF}.supabase.co:5432/postgres", None, (REF, None)),
        (f"host=aws-0.pooler.supabase.com user=postgres.{REF} password={SECRET} dbname=postgres", None, (REF, None)),
        (f"postgresql://postgres:{SECRET}@localhost:5432/postgres", f"https://{REF}.supabase.co", (None, REF)),
        (POOLER_URL, f"https://{OTHER_REF}.supabase.co/", (REF, OTHER_REF)),
        (POOLER_URL, f"https://{REF}.supabase.co", (REF, None)),
        (f"postgresql://postgres:{SECRET}@localhost/postgres", None, (None, None)),
        ("", "not a url", (None, None)),
    ],
)
def test_ref_comes_from_the_database_url_first(
    database_url: str, supabase_url: str | None, expected: tuple[str | None, str | None]
):
    """protects=the ref names the project actually read (pooler user or direct host of DATABASE_URL, never
    SUPABASE_URL), and a second, different ref is reported; fails_when=staging's or another project's links are
    taken for production's because SUPABASE_URL named production while DATABASE_URL pointed elsewhere."""
    assert kr.refs(database_url, supabase_url) == expected


class FakeCursor:
    def __init__(self, sensors: list[Any], mappings: list[Any], log: list[str]) -> None:
        self.sensors, self.mappings, self.log, self.result = sensors, mappings, log, []

    def execute(self, sql: str) -> None:
        self.log.append(sql)
        self.result = self.sensors if sql == kr.SENSORS_SQL else self.mappings if sql == kr.MAPPINGS_SQL else []

    def fetchall(self) -> list[Any]:
        return list(self.result)


class FakeConn:
    def __init__(self, sensors: list[Any], mappings: list[Any]) -> None:
        self.log: list[str] = []
        self.sensors, self.mappings = sensors, mappings
        self.closed = self.rolled_back = False

    def cursor(self) -> FakeCursor:
        return FakeCursor(self.sensors, self.mappings, self.log)

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


def reader(
    sensors: list[Any], mappings: list[Any], env: dict[str, str] | None = None, error: BaseException | None = None
) -> tuple[int, str, str, FakeConn]:
    conn = FakeConn(sensors, mappings)

    def connect(dsn: str, **kw: Any) -> FakeConn:
        assert kw["application_name"] == "frost-keeplist-read" and kw["connect_timeout"] > 0
        if error is not None:
            raise error
        return conn

    out, err = io.StringIO(), io.StringIO()
    code = kr.main(ENV if env is None else env, connect, out, err)
    return code, out.getvalue(), err.getvalue(), conn


def test_reader_reads_in_one_read_only_transaction():
    """protects=the reader only reads, both queries see one snapshot, with a statement timeout, and it prints one
    JSON object; fails_when=it could write to the monitoring database, a link moved between the two reads is
    missed by both, or it hangs the 09:00 run."""
    code, out, err, conn = reader([PLATFORM], [MAPPING])
    assert code == 0 and err == "" and out.count("\n") == 1
    assert conn.log[:2] == [
        "set transaction isolation level repeatable read, read only",
        "set local statement_timeout = '30s'",
    ]
    assert conn.rolled_back and conn.closed
    data = json.loads(out)
    assert data["ref"] == REF and data["counts"]["platform"] == 1 and data["counts"]["legacy"] == 1


class FakePgError(Exception):
    pgcode = "42P01"
    diag = types.SimpleNamespace(message_primary='relation "monitoring.frost_project_mappings" does not exist')


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (Exception(f"connection to {POOLER_URL} failed: password {SECRET} rejected"), "keeplist_read: Exception\n"),
        (
            FakePgError(f"{POOLER_URL}"),
            'keeplist_read: FakePgError 42P01: relation "monitoring.frost_project_mappings" does not exist\n',
        ),
    ],
)
def test_reader_errors_name_the_type_and_sqlstate_only(error: BaseException, expected: str):
    """protects=a failing reader says what failed without its exception text, which can carry the DSN; fails_when=
    the Supabase password reaches the cron log or the status file."""
    code, out, err, _ = reader([], [], error=error)
    assert code == 1 and out == "" and err == expected and SECRET not in err


def test_reader_without_database_url_exits_without_reading():
    """protects=a container without DATABASE_URL is a clear failure; fails_when=it connects to a default
    database and reports an empty, valid link list."""
    code, out, err, conn = reader([PLATFORM], [], env={"SUPABASE_URL": ENV["SUPABASE_URL"]})
    assert code == 2 and out == "" and "DATABASE_URL is not set" in err and conn.log == []


# ---------------------------------------------------------------- the sync: pure parts


def test_full_rate_list_is_parsed_strictly():
    """protects=the env full-rate stations are sent exactly; fails_when=an empty or garbled variable is accepted
    and the 20 full-rate datastreams lose their protection."""
    assert ks.parse_full_rate(" 75367,32961, 40024,88723,32961\n") == ["32961", "40024", "75367", "88723"]
    for bad in ("", " , ", "75367,x", "75367;32961", "\uff17\uff15\uff13\uff16\uff17"):
        with pytest.raises(ks.SyncError):
            ks.parse_full_rate(bad)
    assert ks.env_rows(["1"]) == [row(source="env", claimed_location="1")]


def test_ref_check():
    """protects=links from another Supabase project, or from a container whose two URLs disagree, are refused;
    fails_when=staging links (another project after step 8) fill production's keep list."""
    ks.check_ref(REF, None, REF)
    for ref, other in ((None, None), (OTHER_REF, None), (REF, OTHER_REF)):
        with pytest.raises(ks.SyncError):
            ks.check_ref(ref, other, REF)


def test_reader_output_is_checked_and_rebuilt():
    """protects=only well-typed rows with apply_sync's keys are sent; fails_when=a text id aborts apply_sync, or
    an unexpected key or source slips into the payload."""
    good = kr.build([PLATFORM, BAD_ID], [MAPPING], REF)
    out = ks.check_reader_output(json.dumps(good))
    assert out["rows"] == good["rows"] and out["unreadable"] == 1 and out["ref"] == REF
    for broken in (
        "not json",
        json.dumps({"rows": {}, "counts": {}}),
        json.dumps({**good, "rows": [{**good["rows"][0], "extra": 1}]}),
        json.dumps({**good, "rows": [{**good["rows"][0], "source": "env"}]}),
        json.dumps({**good, "rows": [{**good["rows"][0], "ds_id": "101"}]}),
        json.dumps({**good, "rows": [{**good["rows"][0], "ds_id": True}]}),
        json.dumps({**good, "rows": [{**good["rows"][0], "project_id": 5}]}),
        json.dumps({**good, "counts": {**good["counts"], "platform": 9}}),
        json.dumps({**good, "ref": "x'; drop"}),
    ):
        with pytest.raises(ks.SyncError):
            ks.check_reader_output(broken)


def _b64_in(sql: str) -> bytes:
    m = re.search(r"decode\('([A-Za-z0-9+/=]+)', 'base64'\)", sql)
    assert m, sql
    return base64.b64decode(m[1])


def test_sql_carries_the_rows_as_base64_and_quotes_literals():
    """protects=no project id or Thing name can break out of the SQL, the rows arrive byte for byte, and a dry
    run rolls back; fails_when=a quote in a name ends the literal, or a dry run stores a sync run."""
    rows = [
        row(source="legacy", project_id="p'1", claimed_thing_name='GEO_x\'); drop table "THINGS"; --'),
        row(source="env", claimed_location="75367"),
    ]
    payload = ks.canonical(rows)
    dry = ks.sync_sql("r'ef", "abc", payload, ["frost.geo-insights.nl"], ["sta.wbd-rd.nl"], 20, execute=False)
    assert _b64_in(dry).decode() == payload and json.loads(payload) == sorted(rows, key=lambda r: r["source"])
    assert "drop table" not in dry and "p'1" not in dry
    assert "geo_retention.apply_sync('r''ef', 'abc', convert_from(" in dry
    assert "array['frost.geo-insights.nl']::text[], array['sta.wbd-rd.nl']::text[], 20, false);" in dry
    assert dry.startswith("begin;\n") and dry.endswith("rollback;\n") and "commit" not in dry
    wet = ks.sync_sql("ref", "abc", payload, ["a.b", "c.d"], ["e.f"], 20, execute=True, allow_fewer=True)
    assert "begin" not in wet and "rollback" not in wet and "array['a.b', 'c.d']::text[], array['e.f']::text[]" in wet
    assert wet.rstrip().endswith(", 20, true);")
    assert ks.lit("o'brien\\") == "'o''brien\\'"
    with pytest.raises(ValueError):
        ks.lit("a\x00b")


def test_payload_hash_does_not_depend_on_order():
    """protects=the same links give the same sha256 run after run; fails_when=a different row order from the
    database looks like a changed keep list."""
    a, b = row(source="env", claimed_location="1"), row(source="legacy", ds_id=5)
    assert ks.sha256(ks.canonical([a, b])) == ks.sha256(ks.canonical([b, a]))
    assert ks.canonical([a]).isascii()


def test_remote_command_keeps_the_container_variables_unexpanded():
    """protects=psql's user and database are expanded inside the FROST container, and only --execute runs as one
    committed transaction; fails_when=the remote shell expands $POSTGRES_USER to nothing, or a dry run commits."""
    cmd = ks.remote_psql("root@h", Path("/k"), "frost-frost-db-1", execute=True)
    assert cmd[:3] == ["ssh", "-i", str(Path("/k"))] and "BatchMode=yes" in cmd and cmd[-2] == "root@h"
    remote = shlex.split(cmd[-1])
    assert remote[:6] == ["docker", "exec", "-i", "frost-frost-db-1", "sh", "-c"]
    assert remote[6] == (
        'exec psql -X -At -v ON_ERROR_STOP=1 --single-transaction -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f -'
    )
    assert "--single-transaction" not in ks.remote_psql("root@h", Path("/k"), "db", execute=False)[-1]


def test_apply_result_is_read_from_psql_output():
    """protects=the verdict is read from apply_sync's JSON line, not from command tags; fails_when=a SET or
    BEGIN line is taken for the result, or no result counts as OK."""
    assert ks.parse_apply('BEGIN\nSET\n{"status": "ok", "n_env": 4}\nROLLBACK\n')["n_env"] == 4
    for bad in ("SET\n", '{"status": "maybe"}', "{not json"):
        with pytest.raises(ks.SyncError):
            ks.parse_apply(bad)


def test_cutover_guard():
    """protects=from the cutover date the sync FAILs until a production link reader is named (owner decision
    12-23), a missing file means the default date, and a garbled file is refused; fails_when=after the cutover
    a keep list without production's links is reported OK and retention drops stations a project uses."""
    before, on = dt.date(2027, 1, 17), ks.DEFAULT_CUTOVER
    assert ks.cutover_problem({}, before) is None
    assert "the platform cutover date 2027-01-18 has come" in (ks.cutover_problem({}, on) or "")
    assert ks.cutover_problem({"platform_cutover": "2027-02-01"}, on) is None
    assert "not a YYYY-MM-DD date" in (ks.cutover_problem({"platform_cutover": "1 feb"}, before) or "")
    assert "not a reader this script knows" in (ks.cutover_problem({"production_reader": "x"}, before) or "")


def test_production_reader_switches_the_container():
    """protects=naming production_reader = api-prod is accepted after the cutover and moves the reader to
    production's platform api (service api-prod, profile production); without it the legacy monitoring reads;
    fails_when=the switch is refused, or reads from the wrong container."""
    on = dt.date(2027, 1, 18)
    assert ks.cutover_problem({"production_reader": "api-prod"}, on) is None
    assert ks.cutover_problem({"production_reader": "api-prod"}, on - dt.timedelta(days=1)) is None
    assert ks.reader_service({"production_reader": "api-prod"}) == ("api-prod", "production")
    assert ks.reader_service({}) == ks.reader_service({"production_reader": ""}) == ("monitoring", None)
    assert ks.compose(Path("/opt/x"), "ps", "-q", "api-prod", profile="production")[-5:] == [
        "--profile", "production", "ps", "-q", "api-prod",
    ]
    assert "--profile" not in ks.compose(Path("/opt/x"), "ps", "-q", "monitoring")


def test_config_file_is_read_strictly(tmp_path: Path):
    """protects=only the two known keys are read, comments and blanks allowed; fails_when=a typo'd key is
    ignored and the default date silently applies."""
    conf = tmp_path / "frost-keeplist.conf"
    assert ks.read_config(conf) == {}
    conf.write_text("# moved with the cutover\nplatform_cutover = 2027-02-01  # owner\n\nproduction_reader =\n")
    assert ks.read_config(conf) == {"platform_cutover": "2027-02-01", "production_reader": ""}
    for bad in ("platform_cutover 2027-02-01\n", "cutover = 2027-02-01\n"):
        conf.write_text(bad)
        with pytest.raises(ks.SyncError):
            ks.read_config(conf)


def test_quiet_hours():
    """protects=nothing is sent during the backup hours (plan 6.1); fails_when=a manual run at 03:00 holds a
    connection while pg_dump runs."""
    assert ks.in_quiet_hours(T("2027-01-20T02:45Z")) and ks.in_quiet_hours(T("2027-01-20T06:29Z"))
    assert not ks.in_quiet_hours(T("2027-01-20T06:30Z")) and not ks.in_quiet_hours(T("2027-01-20T09:00Z"))


# ---------------------------------------------------------------- the whole run


def apply_result(
    status: str = "ok", n_legacy: int = 3, n_platform: int = 1, n_env: int = 4, **extra: Any
) -> dict[str, Any]:
    return {
        "run_id": 3,
        "status": status,
        "reason": None,
        "n_legacy": n_legacy,
        "n_platform": n_platform,
        "n_env": n_env,
        "n_sc_ok": 6,
        "n_non_sc": 1,
        "n_other_server": 1,
        "n_other_kept": 1,
        "n_mismatch": 0,
        "n_keep": 6,
        "n_added": 2,
        "fullrate_ds": 20,
        "mismatches": {},
        **extra,
    }


Reply = subprocess.CompletedProcess[str] | BaseException


class FakeRun:
    """Answers the four commands the sync runs. The reader is the real keeplist_read.main against a fake
    database, with secrets in its environment."""

    def __init__(
        self,
        sensors: Sequence[Any] = (PLATFORM, LEGACY_COLUMN, LEGACY_META, HAND_MADE),
        mappings: Sequence[Any] = (MAPPING,),
        env: dict[str, str] | None = None,
        full_rate: Reply | None = None,
        ssh: Reply | Callable[[str], Reply] | None = None,
        reader_error: BaseException | None = None,
        service: str = "monitoring",
        running: int = 1,
    ) -> None:
        self.sensors, self.mappings, self.env = list(sensors), list(mappings), env or ENV
        self.full_rate = full_rate or subprocess.CompletedProcess([], 0, FULL_RATE + "\n", "")
        self.ssh = ssh if ssh is not None else (lambda sql: ok(f"SET\n{json.dumps(apply_result())}\n"))
        self.reader_error = reader_error
        self.service, self.running = service, running
        self.calls: list[tuple[list[str], str]] = []

    @property
    def pushed(self) -> list[tuple[list[str], str]]:
        return [c for c in self.calls if c[0][0] == "ssh"]

    def __call__(self, command: Sequence[str], stdin: str) -> subprocess.CompletedProcess[str]:
        cmd = list(command)
        self.calls.append((cmd, stdin))
        if cmd[:2] == ["docker", "compose"] and "ps" in cmd:
            assert cmd[-3:] == ["ps", "-q", self.service]
            # api-prod is in compose profile "production": unknown to compose unless it is named
            assert (cmd[-5:-3] == ["--profile", "production"]) == (self.service == "api-prod")
            return ok("0123456789ab\n" * self.running)
        if cmd[:2] == ["docker", "compose"] and "exec" in cmd:
            assert cmd[-5:] == ["exec", "-T", "connector", "printenv", ks.FULL_RATE_VAR]
            return reply(self.full_rate)
        if cmd[:2] == ["docker", "exec"]:
            assert cmd == ["docker", "exec", "-i", "0123456789ab", "python3", "-"]
            assert stdin == (FROST / "keeplist_read.py").read_text(encoding="utf-8")
            conn = FakeConn(self.sensors, self.mappings)

            def connect(dsn: str, **kw: Any) -> FakeConn:
                if self.reader_error is not None:
                    raise self.reader_error
                return conn

            out, err = io.StringIO(), io.StringIO()
            code = kr.main(self.env, connect, out, err)
            return subprocess.CompletedProcess(cmd, code, out.getvalue(), err.getvalue())
        if cmd[0] == "ssh":
            answer = self.ssh(stdin) if callable(self.ssh) else self.ssh
            return reply(answer)
        raise AssertionError(f"unexpected command {cmd}")


def ok(stdout: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 0, stdout, "")


def reply(answer: Reply) -> subprocess.CompletedProcess[str]:
    if isinstance(answer, BaseException):
        raise answer
    return answer


@pytest.fixture
def sync(tmp_path: Path) -> Any:
    status = tmp_path / "state" / "sync.json"
    conf = tmp_path / "frost-keeplist.conf"
    conf.write_text("platform_cutover = 2027-02-01\n")  # the runs below are before it

    def run(fake: FakeRun, *args: str, now: str = "2027-01-20T09:00Z") -> tuple[int, dict[str, Any] | None]:
        clock = dt.datetime.fromisoformat(now.replace("Z", "+00:00"))
        code = ks.main(["--status-file", str(status), "--config", str(conf), *args], fake, clock=lambda: clock)
        return code, json.loads(status.read_text()) if status.exists() else None

    return run


def test_dry_run_rolls_back_and_writes_no_status(sync: Any, capsys: pytest.CaptureFixture[str]):
    """protects=without --execute apply_sync runs in BEGIN ... ROLLBACK and no status is written; fails_when=a
    look at the verdict stores a sync run, or overwrites a FAIL the health check would mail."""
    fake = FakeRun()
    code, status = sync(fake)
    assert code == 0 and status is None
    [(cmd, sql)] = fake.pushed
    assert sql.startswith("begin;") and sql.endswith("rollback;\n") and "--single-transaction" not in cmd[-1]
    out = capsys.readouterr().out
    assert "DRYRUN: 3 legacy, 1 platform, 4 full-rate links (0 unreadable, 1 sensors without a link)" in out
    assert f"from Supabase {REF}" in out and "rolled back" in out


def test_execute_commits_and_writes_status(sync: Any):
    """protects=--execute runs under --single-transaction with the rows the sources gave, and writes the status
    server_health reads; fails_when=a committed run leaves no status, or the status loses when the job first ran."""
    fake = FakeRun()
    code, status = sync(fake, "--execute")
    assert code == 0 and status is not None
    [(cmd, sql)] = fake.pushed
    assert "--single-transaction" in cmd[-1] and "begin" not in sql and "rollback" not in sql
    sent = json.loads(_b64_in(sql))
    assert {r["source"] for r in sent} == {"legacy", "platform", "env"}
    assert sorted(r["claimed_location"] for r in sent if r["source"] == "env") == ["32961", "40024", "75367", "88723"]
    assert status["result"] == "OK" and status["supabase_ref"] == REF and status["apply"]["n_keep"] == 6
    assert status["counts"] == {"legacy": 3, "platform": 1, "env": 4}
    assert status["payload_sha256"] == ks.sha256(ks.canonical(sent)) and f"'{status['payload_sha256']}'" in sql
    assert status["first_run"] == status["last_ok"] == status["time"] == "2027-01-20T09:00:00+00:00"
    code, again = sync(FakeRun(), "--execute", now="2027-01-21T09:00Z")
    assert again is not None and again["first_run"] == "2027-01-20T09:00:00+00:00"
    assert again["last_ok"] == "2027-01-21T09:00:00+00:00"


def test_apply_sync_fail_is_a_fail(sync: Any):
    """protects=a link failing FROST's identity check makes the run FAIL with the reason and each mismatch, and
    keeps the last OK time; fails_when=a wrong link is reported OK and retention trusts the list."""
    sync(FakeRun(), "--execute", now="2027-01-19T09:00Z")
    bad = apply_result(
        "fail", reason="1 link(s) failed the identity check", n_mismatch=1, mismatches={"mismatch:location": 1}
    )
    code, status = sync(FakeRun(ssh=lambda sql: ok(json.dumps(bad) + "\n")), "--execute")
    assert code == 1 and status is not None and status["result"] == "FAIL"
    assert status["message"] == "apply_sync: 1 link(s) failed the identity check; mismatches: mismatch:location=1"
    assert status["last_ok"] == "2027-01-19T09:00:00+00:00" and status["apply"]["status"] == "fail"
    # a dry run reports the same FAIL, exit 1, and writes nothing
    code, after = sync(FakeRun(ssh=lambda sql: ok(json.dumps(bad) + "\n")))
    assert code == 1 and after == status


def test_unreadable_links_fail_even_when_apply_sync_passes(sync: Any):
    """protects=a link the reader could not read always FAILs the run; fails_when=apply_sync's verdict on the
    empty row is ever relaxed and the unreadable link is quietly ignored."""
    fake = FakeRun(
        sensors=[PLATFORM, LEGACY_COLUMN, LEGACY_META, BAD_ID],
        ssh=lambda sql: ok(json.dumps(apply_result(n_platform=2)) + "\n"),
    )
    code, status = sync(fake, "--execute")
    assert code == 1 and status is not None and status["unreadable"] == 1
    assert status["message"] == "1 link(s) the reader could not read"


def test_counts_must_match_what_apply_sync_stored(sync: Any):
    """protects=apply_sync must have stored every row sent; fails_when=rows are lost between the two servers
    and the run still says OK."""
    code, status = sync(FakeRun(ssh=lambda sql: ok(json.dumps(apply_result(n_env=3)) + "\n")), "--execute")
    assert code == 1 and status is not None and "apply_sync counted" in status["message"]


def test_another_supabase_project_is_refused_before_anything_is_sent(sync: Any):
    """protects=links from a project other than the expected one never reach FROST (staging until step 8 shares
    the project; after that it must not); fails_when=another project's links are appended to the keep list."""
    other = {
        **ENV,
        "DATABASE_URL": POOLER_URL.replace(REF, OTHER_REF),
        "SUPABASE_URL": f"https://{OTHER_REF}.supabase.co",
    }
    fake = FakeRun(env=other)
    code, status = sync(fake, "--execute")
    assert code == 1 and fake.pushed == [] and status is not None
    assert status["message"] == f"the links come from Supabase project {OTHER_REF}, expected {REF}; nothing sent"
    assert status["supabase_ref"] == OTHER_REF and status["apply"] is None
    fake = FakeRun(env={**ENV, "SUPABASE_URL": f"https://{OTHER_REF}.supabase.co"})
    assert sync(fake)[0] == 1 and fake.pushed == []
    assert sync(FakeRun(env=other), "--expected-ref", OTHER_REF)[0] == 0


@pytest.mark.parametrize(
    ("fake", "expected"),
    [
        (FakeRun(full_rate=subprocess.CompletedProcess([], 1, "", "")), "is not set in the connector container"),
        (FakeRun(full_rate=subprocess.CompletedProcess([], 0, " \n", "")), "is empty"),
        (FakeRun(full_rate=subprocess.CompletedProcess([], 0, "75367,abc\n", "")), "not a station number"),
        (FakeRun(full_rate=subprocess.CompletedProcess([], 125, "", "service not running")), "(exit 125)"),
        (
            FakeRun(reader_error=RuntimeError(f"boom {SECRET}")),
            "the link reader failed (exit 1): keeplist_read: RuntimeError",
        ),
        (FakeRun(env={"SUPABASE_URL": ENV["SUPABASE_URL"]}), "the link reader failed (exit 2)"),
    ],
)
def test_a_source_that_cannot_be_read_fails_before_sending(sync: Any, fake: FakeRun, expected: str):
    """protects=a source that cannot be read stops the run before anything is sent (plan 5 STOP rules);
    fails_when=a missing full-rate list or a broken reader is sent as an empty, valid list."""
    code, status = sync(fake, "--execute")
    assert code == 1 and fake.pushed == [] and status is not None and status["result"] == "FAIL"
    assert expected in status["message"] and status["message"].endswith("; nothing sent")


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (
            subprocess.CompletedProcess(
                [], 255, "", "ssh: connect to host 49.12.222.122 port 22: Connection timed out"
            ),
            "ssh failed: ssh: connect to host",
        ),
        (
            subprocess.CompletedProcess(
                [], 3, "", 'psql:<stdin>:4: ERROR:  3F000: schema "geo_retention" does not exist'
            ),
            "psql exit 3 (nothing stored): psql:<stdin>:4: ERROR: 3F000",
        ),
        (subprocess.CompletedProcess([], 1, "", "Error response from daemon: No such container"), "outcome unclear"),
        (subprocess.TimeoutExpired(["ssh"], 120), "TimeoutExpired sending the links; it may still commit"),
        (subprocess.CompletedProcess([], 0, "SET\n", ""), "apply_sync returned no result"),
    ],
)
def test_ssh_and_psql_failures_are_a_fail(sync: Any, answer: Reply, expected: str):
    """protects=a failed push is a FAIL that says whether anything may have been stored; fails_when=an
    unreachable server 2 or a missing schema is reported OK, or crashes without a status."""
    code, status = sync(FakeRun(ssh=lambda sql: answer), "--execute")
    assert code == 1 and status is not None and status["result"] == "FAIL"
    assert expected in status["message"] and "(to 49.12.222.122)" in status["message"]


def test_quiet_hours_skip(sync: Any):
    """protects=nothing runs between 02:45 and 06:30 UTC; fails_when=it connects to FROST during the dumps."""
    fake = FakeRun()
    code, status = sync(fake, "--execute", now="2027-01-20T03:00Z")
    assert code == 0 and fake.calls == [] and status is not None and status["result"] == "SKIP"


def test_no_push_only_reads(sync: Any, capsys: pytest.CaptureFixture[str]):
    """protects=--no-push reads the sources and sends nothing (the read-only check before G2); fails_when=it
    reaches server 2."""
    fake = FakeRun()
    code, status = sync(fake, "--no-push")
    assert code == 0 and status is None and fake.pushed == []
    assert "not sent (--no-push)" in capsys.readouterr().out


def test_options_that_reach_a_shell_are_checked(sync: Any):
    """protects=the container name, hosts and ref that end up in a remote command or SQL are validated;
    fails_when=a typo'd option injects into the ssh command line."""
    for bad in (
        ["--db-container", "x; rm -rf /"],
        ["--our-host", "a b"],
        ["--expected-ref", "x'"],
        ["--monitoring-container", "$(id)"],
        ["--reader-container", "a b"],
        ["--foreign-host", "a'b"],
        ["--foreign-host", "frost.geo-insights.nl"],
    ):
        with pytest.raises(SystemExit):
            sync(FakeRun(), *bad)


def test_now_is_for_dry_runs_only(sync: Any, capsys: pytest.CaptureFixture[str]):
    """protects=--now cannot move the cutover rule of a committed run; fails_when=--execute --now 2027-01-01
    keeps sending staging's links after the cutover."""
    fake = FakeRun()
    with pytest.raises(SystemExit) as stop:
        sync(fake, "--execute", "--now", "2027-01-01T09:00Z", now="2027-02-02T09:00Z")
    assert stop.value.code == 2 and fake.calls == []
    assert "--now is for dry runs only" in capsys.readouterr().err
    code, status = sync(FakeRun(), "--now", "2027-01-01T09:00Z", now="2027-02-02T09:00Z")
    assert code == 0 and status is None


def test_after_the_cutover_nothing_is_sent(sync: Any, tmp_path: Path):
    """protects=from the cutover date the run FAILs before reading or sending; fails_when=the 09:00 run keeps
    sending staging's links as if they were all of them."""
    fake = FakeRun()
    code, status = sync(fake, "--execute", now="2027-02-01T09:00Z")
    assert code == 1 and fake.calls == [] and status is not None and status["result"] == "FAIL"
    assert "the platform cutover date 2027-02-01 has come" in status["message"]
    assert status["message"].endswith("; nothing sent")


def test_after_the_cutover_the_production_reader_reads_and_sends(sync: Any, tmp_path: Path):
    """protects=with production_reader = api-prod the run after the cutover reads in production's api container,
    checks the same Supabase ref and sends; the status names the reader; fails_when=the named reader is ignored
    and the retired monitoring container is asked, or the ref check is skipped for it."""
    (tmp_path / "frost-keeplist.conf").write_text("platform_cutover = 2027-02-01\nproduction_reader = api-prod\n")
    fake = FakeRun(service="api-prod")
    code, status = sync(fake, "--execute", now="2027-02-02T09:00Z")
    assert code == 0 and status is not None and status["result"] == "OK", status
    assert status["reader"] == "api-prod" and status["supabase_ref"] == REF and len(fake.pushed) == 1
    assert f"from Supabase {REF} via api-prod" in status["message"]
    other = {**ENV, "SUPABASE_URL": f"https://{OTHER_REF}.supabase.co"}
    fake = FakeRun(service="api-prod", env=other)
    code, status = sync(fake, "--execute", now="2027-02-02T09:00Z")
    assert code == 1 and fake.pushed == [] and status is not None
    assert "the api-prod container's DATABASE_URL" in status["message"]


@pytest.mark.parametrize("running", [0, 2])
def test_a_production_reader_that_is_not_running_fails(sync: Any, tmp_path: Path, running: int):
    """protects=api-prod not running (production not started, or stopped) is a FAIL before anything is read or
    sent; fails_when=the run falls back to the monitoring container or sends an empty list."""
    (tmp_path / "frost-keeplist.conf").write_text("platform_cutover = 2027-02-01\nproduction_reader = api-prod\n")
    fake = FakeRun(service="api-prod", running=running)
    code, status = sync(fake, "--execute", now="2027-02-02T09:00Z")
    assert code == 1 and fake.pushed == [] and status is not None
    assert f"cannot find one running api-prod container in {ks.COMPOSE_DIR} (exit 0, {running} found)" in status["message"]
    assert not any(c[0][:2] == ["docker", "exec"] for c in fake.calls)


def test_foreign_hosts_and_allow_fewer_reach_apply_sync(sync: Any, capsys: pytest.CaptureFixture[str]):
    """protects=the known other servers and --allow-fewer go to apply_sync and the status; an unknown server is
    named in the FAIL; fails_when=a link to an unknown server is quietly accepted, or a run with fewer links
    passes without anyone choosing that."""
    fake = FakeRun()
    code, status = sync(fake, "--execute", "--allow-fewer")
    [(_, sql)] = fake.pushed
    assert "array['sta.wbd-rd.nl', 'sta-server.collaborall.net']::text[], 20, true);" in sql
    assert code == 0 and status is not None and status["allow_fewer"] is True
    assert "fewer links accepted (--allow-fewer)" in status["message"]
    bad = apply_result("fail", reason="1 link(s) failed the identity check", n_mismatch=1,
                       mismatches={"mismatch:unknown_server": 1}, unknown_servers=["frost.example.org"])
    code, status = sync(FakeRun(ssh=lambda sql: ok(json.dumps(bad) + "\n")), "--execute")
    assert code == 1 and status is not None
    assert status["message"].endswith("mismatches: mismatch:unknown_server=1; unknown servers: frost.example.org")


def test_an_unexpected_error_is_a_fail_with_its_type_only(sync: Any):
    """protects=any other exception ends in a FAIL status naming only its type, and says whether the push may have
    run; fails_when=a crash leaves the old OK status for the health check, or prints a message carrying a value."""
    code, status = sync(FakeRun(ssh=lambda sql: ValueError(f"x {SECRET}")), "--execute")
    assert code == 1 and status is not None and status["result"] == "FAIL" and SECRET not in json.dumps(status)
    assert status["message"] == "unexpected ValueError; the links may have been sent, the next run tells"
    assert "sending" not in status

    class Broken(FakeRun):
        def __call__(self, command: Sequence[str], stdin: str) -> subprocess.CompletedProcess[str]:
            raise KeyError(SECRET)

    code, status = sync(Broken(), "--execute")
    assert code == 1 and status is not None and status["message"] == "unexpected KeyError; nothing sent"


def test_no_environment_value_leaks(sync: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch):
    """protects=no environment value but the full-rate list reaches stdout, stderr or the status file, on success
    and on failure; fails_when=the Supabase password or another secret ends up in the cron log or on disk."""
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    texts = []
    for fake, args in (
        (FakeRun(), ["--execute"]),
        (FakeRun(), []),
        (FakeRun(reader_error=RuntimeError(POOLER_URL)), ["--execute"]),
        (FakeRun(ssh=lambda sql: subprocess.CompletedProcess([], 255, "", "lost")), ["--execute"]),
    ):
        _, status = sync(fake, *args)
        captured = capsys.readouterr()
        texts += [captured.out, captured.err, json.dumps(status)]
    blob = "\n".join(texts)
    for value in ENV.values():
        if value != ENV["SUPABASE_URL"]:  # the ref is public and reported; the URL itself is never printed
            assert value not in blob
    assert SECRET not in blob and "pooler.supabase.com" not in blob and ENV["SUPABASE_URL"] not in blob
