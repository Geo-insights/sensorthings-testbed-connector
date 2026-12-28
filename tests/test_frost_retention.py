"""Tests for deploy/frost/frost-retention (plan docs/designs/frost-partition-upkeep.md, Part B).

The SQL itself was rehearsed on the local stack (deploy/frost/partition-test); these tests pin the
rules, the SQL builders' safety properties, and the command flow against a fake psql."""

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

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "frost" / "frost-retention"


def _load() -> Any:
    loader = importlib.machinery.SourceFileLoader("frost_retention", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


fr = _load()
fp = fr.fp
UTC = dt.UTC
NOW = dt.datetime(2027, 2, 3, 10, 0, tzinfo=UTC)


def t(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text).replace(tzinfo=UTC)


def ep(text: str | None) -> float | None:
    return None if text is None else t(text).timestamp()


def catalog() -> str:
    rows = [{"name": "OBS_OLD", "is_default": False, "lower": None, "upper": ep("2026-12-22"), "pkey": True, "leaf": True}]
    day = t("2026-12-22")
    while day < t("2027-03-02"):
        nxt = day + dt.timedelta(days=7)
        rows.append({"name": f"OBS_{day:%Y%m%d}", "is_default": False, "lower": day.timestamp(),
                     "upper": nxt.timestamp(), "pkey": True, "leaf": True})
        day = nxt
    rows.append({"name": "OBS_FUTURE", "is_default": False, "lower": day.timestamp(), "upper": None,
                 "pkey": True, "leaf": True})
    return json.dumps(rows)


def good_state(**over: Any) -> dict[str, Any]:
    keep = ["10005", "32961", "40024", "75367", "88723"]
    st = {
        "sync": {"run_id": 7, "status": "ok", "reason": None, "finished": (NOW - dt.timedelta(hours=2)).timestamp(),
                 "n_keep": 5, "fullrate_ds": 20, "n_mismatch": 0},
        "max_keep": 5, "keep": keep,
        "signoff": {"id": 3, "signed_by": "owner", "signed": 0, "stations": keep},
        "problems": [], "sc_ds": 6996, "runs": [], "stage": [], "retired": [], "log_triggers": [],
    }
    st.update(over)
    return st


# ------------------------------------------------------------------------------- names

@pytest.mark.parametrize("name", ["OBS_FUTURE", "OBS_PROPERTIES", 'OBS_2026"; drop', "obs_20261222", "OBS_2026122"])
def test_only_finite_slices_are_accepted(name: str):
    with pytest.raises(ValueError):
        fr.check_slice(name)


def test_names_are_quoted_and_schemas_fixed():
    assert fr.src("OBS_20261222") == 'public."OBS_20261222"'
    assert fr.keeper("OBS_OLD") == 'obs_stage."OBS_OLD_keep"'
    assert fr.ident('a"b') == '"a""b"'
    assert fr.retired_name("OBS_OLD", dt.date(2027, 2, 3)) == "OBS_OLD_retired_20270203"


def test_retired_index_names_fit_in_63_bytes():
    longest = "OBS_20261222_DATASTREAM_ID_PHENOMENON_TIME_START_idx"
    assert len(longest[:53] + "_r20270203") <= 63


# ------------------------------------------------------------------------------ bounds

def test_week_and_obs_old_bounds_are_read():
    assert fr.parse_bound("FOR VALUES FROM ('2026-12-22 00:00:00+00') TO ('2026-12-29 00:00:00+00')") == (
        "2026-12-22 00:00:00+00", "2026-12-29 00:00:00+00")
    assert fr.parse_bound("FOR VALUES FROM (MINVALUE) TO ('2026-12-22 00:00:00+00')") == (None, "2026-12-22 00:00:00+00")


@pytest.mark.parametrize("expr", ["FOR VALUES FROM ('2027-03-02 00:00:00+00') TO (MAXVALUE)", "DEFAULT",
                                  "FOR VALUES FROM ('2026-12-22 00:00:00+01') TO ('2026-12-29 00:00:00+01')",
                                  "FOR VALUES FROM ('2026-12-22 00:00:00+00') TO ('2026-12-29 00:00:00+00'); drop"])
def test_other_bounds_stop(expr: str):
    with pytest.raises(fr.Stop):
        fr.parse_bound(expr)


def test_bound_check_writes_out_the_partition_constraint():
    week = fr.bound_check_sql("FOR VALUES FROM ('2026-12-22 00:00:00+00') TO ('2026-12-29 00:00:00+00')")
    assert week == ("check (\"PHENOMENON_TIME_START\" is not null and \"PHENOMENON_TIME_START\" >= "
                    "'2026-12-22 00:00:00+00'::timestamptz and \"PHENOMENON_TIME_START\" < '2026-12-29 00:00:00+00'::timestamptz)")
    old = fr.bound_check_sql("FOR VALUES FROM (MINVALUE) TO ('2026-12-22 00:00:00+00')")
    assert ">=" not in old and "is not null" in old


def test_a_slice_waits_35_days_after_its_end():
    week = fp.Slice("OBS_20261222", t("2026-12-22"), t("2026-12-29"))
    assert fr.eligible(week, t("2027-02-02")) is None
    assert "2027-02-02" in fr.eligible(week, t("2027-02-01 23:59"))
    assert fr.eligible(fp.Slice("OBS_FUTURE", t("2027-03-02"), None), t("2030-01-01")) is not None


# ---------------------------------------------------------------------------- keep list

def test_a_fresh_signed_keep_list_passes():
    assert fr.keeplist_problems(good_state(), NOW, auto_on=False) == []


@pytest.mark.parametrize("change, expect", [
    ({"sync": None}, "no keep-list sync"),
    ({"sync": {"run_id": 8, "status": "fail", "reason": "x", "finished": NOW.timestamp(), "fullrate_ds": 20}}, "is fail"),
    ({"sync": {"run_id": 8, "status": "ok", "finished": (NOW - dt.timedelta(hours=37)).timestamp(), "fullrate_ds": 20}},
     "older than 36 h"),
    ({"max_keep": 6}, "fewer than the 6"),
    ({"sync": {"run_id": 8, "status": "ok", "finished": NOW.timestamp(), "fullrate_ds": 19}}, "19 full-rate"),
    ({"signoff": None}, "never been signed off"),
    ({"problems": [{"problem": "classifiers disagree", "n": 1, "example": 5}]}, "classifier problem"),
])
def test_keep_list_stop_rules(change: dict[str, Any], expect: str):
    problems = fr.keeplist_problems(good_state(**change), NOW, auto_on=True)
    assert any(expect in p for p in problems), problems


def test_stations_added_since_sign_off_stop_until_g8():
    st = good_state(keep=["10005", "32961", "40024", "75367", "88723", "99999"], max_keep=6)
    assert any("sign off again" in p for p in fr.keeplist_problems(st, NOW, auto_on=False))
    assert fr.keeplist_problems(st, NOW, auto_on=True) == []


def test_a_signed_station_missing_always_stops():
    st = good_state(keep=["32961", "40024", "75367", "88723"], max_keep=4)
    assert any("missing from the keep list" in p for p in fr.keeplist_problems(st, NOW, auto_on=True))


def test_sc_datastream_count_may_move_ten_percent():
    assert fr.sc_count_problem(6996, None) is None
    assert fr.sc_count_problem(7600, 6996) is None
    assert fr.sc_count_problem(7800, 6996) is not None
    assert fr.sc_count_problem(6200, 6996) is not None


def test_disk_needs_one_and_a_half_keepers_plus_25_gb():
    gb = 1024**3
    assert fr.disk_problem(40 * gb, 20 * gb, 0.5) is None  # 15 + 25
    assert fr.disk_problem(39 * gb, 20 * gb, 0.5) is not None


# --------------------------------------------------------------------------------- drop

def run(slice_: str, state: str = "swapped", swapped: dt.datetime | None = None) -> dict[str, Any]:
    return {"slice": slice_, "state": state, "swapped": (swapped or t("2027-02-03")).timestamp()}


def test_a_week_is_dropped_after_8_days():
    assert fr.drop_gate(run("OBS_20261222"), t("2027-02-10 23:00"), False) is not None
    assert fr.drop_gate(run("OBS_20261222"), t("2027-02-11"), False) is None


def test_obs_old_needs_7_days_and_the_backup_check():
    assert fr.drop_gate(run("OBS_OLD"), t("2027-02-10"), False) is not None
    assert fr.drop_gate(run("OBS_OLD"), t("2027-02-09"), True) is not None
    assert fr.drop_gate(run("OBS_OLD"), t("2027-02-10"), True) is None


def test_only_a_swapped_run_is_dropped():
    assert "not swapped" in fr.drop_gate(run("OBS_20261222", "copied"), t("2030-01-01"), True)


# ------------------------------------------------------------------------- shape, indexes

PK = {"name": "OBS_20261222_pkey", "primary": True, "con": "OBS_20261222_pkey",
      "def": 'CREATE UNIQUE INDEX "OBS_20261222_pkey" ON public."OBS_20261222" USING btree ("ID")'}
DSI = {"name": "OBS_20261222_DATASTREAM_ID_PHENOMENON_TIME_START_idx", "primary": False, "con": None,
       "def": 'CREATE INDEX "OBS_20261222_DATASTREAM_ID_PHENOMENON_TIME_START_idx" ON public."OBS_20261222" '
              'USING btree ("DATASTREAM_ID", "PHENOMENON_TIME_START" DESC)'}
FK = {"name": "OBS_DS_FKEY",
      "def": 'FOREIGN KEY ("DATASTREAM_ID") REFERENCES "DATASTREAMS"("ID") ON UPDATE CASCADE ON DELETE CASCADE'}


def kidx(i: dict[str, Any]) -> dict[str, Any]:
    return dict(i, **{"def": i["def"].replace(' ON public."OBS_20261222" ', ' ON obs_stage."OBS_20261222_keep" ')})


def shape(**over: Any) -> dict[str, Any]:
    sh = {"src_indexes": [PK, DSI], "src_fks": [FK], "src_checks": [],
          "parent_indexes": [{"name": "OBS_DS_PHENTIME", "primary": False, "con": None,
                              "def": 'CREATE INDEX "OBS_DS_PHENTIME" ON ONLY public."OBSERVATIONS" '
                                     'USING btree ("DATASTREAM_ID", "PHENOMENON_TIME_START" DESC)'}],
          "parent_fks": [FK], "keeper_indexes": [kidx(PK), kidx(DSI)], "keeper_fks": [FK],
          "keeper_checks": [{"name": "OBS_20261222_bound", "def": "CHECK (...)"}], "src_acl": [], "keeper_acl": []}
    sh.update(over)
    return sh


def test_a_matching_keeper_has_no_shape_problems():
    assert fr.shape_problems(shape()) == []


@pytest.mark.parametrize("change, expect", [
    ({"keeper_indexes": [kidx(PK)]}, "indexes differ"),
    ({"keeper_fks": []}, "foreign keys differ"),
    ({"keeper_checks": []}, "no CHECK"),
    ({"keeper_acl": ["geo_insights_api_ro=r/sensorthings"]}, "grants differ"),
    ({"keeper_indexes": [kidx(DSI)], "src_indexes": [DSI]}, "no primary key"),
])
def test_keeper_shape_problems(change: dict[str, Any], expect: str):
    assert any(expect in p for p in fr.shape_problems(shape(**change)))


def test_index_definitions_move_to_the_keeper_once():
    assert fr.keeper_index_sql(DSI["def"], "OBS_20261222") == kidx(DSI)["def"] + ";"
    with pytest.raises(fr.Stop):
        fr.keeper_index_sql(DSI["def"], "OBS_20261229")


def test_the_primary_key_is_rebuilt_as_a_constraint_of_the_same_name():
    sql = fr.index_sql("OBS_20261222", [PK, DSI])
    assert 'add constraint "OBS_20261222_pkey" primary key ("ID")' in sql
    with pytest.raises(fr.Stop):
        fr.index_sql("OBS_20261222", [dict(PK, **{"def": PK["def"].replace('("ID")', '("ID", "DATASTREAM_ID")')})])


# --------------------------------------------------------------------------- SQL builders

COLS = ["PHENOMENON_TIME_START", "DATASTREAM_ID", "ID"]
BOUND = "FOR VALUES FROM ('2026-12-22 00:00:00+00') TO ('2026-12-29 00:00:00+00')"


def test_reads_and_copies_use_only_the_slice_itself():
    assert 'from only public."OBS_20261222"' in fr.report_sql("OBS_20261222")
    assert "read only" in fr.report_sql("OBS_20261222")
    copy = fr.copy_sql("OBS_20261222", COLS, [], BOUND)
    assert 'from only public."OBS_20261222" o where not exists (select 1 from geo_retention.drop_ds' in copy
    assert 'add constraint "OBS_20261222_bound" check' in copy


def test_obs_old_keeps_its_own_range_check():
    copy = fr.copy_sql("OBS_OLD", COLS, [{"name": "obs_old_range", "def": "CHECK (x)"}], BOUND)
    assert 'add constraint "obs_old_range" CHECK (x)' in copy and "_bound" not in copy


def test_swap_locks_in_the_fixed_order_before_any_change():
    sql = fr.swap_sql("OBS_20261222", COLS, BOUND, dt.date(2027, 2, 3), 3)
    order = ['public."DATASTREAMS"', 'public."FEATURES"', 'public."OBSERVATIONS"', 'public."OBS_20261222"',
             'obs_stage."OBS_20261222_keep"']
    loop = sql[sql.index("do $lock$"):sql.index("end $lock$")]
    assert [loop.index(f"array['{r}', 'access exclusive']") for r in order] == sorted(
        loop.index(f"array['{r}', 'access exclusive']") for r in order)
    assert sql.index("end $lock$") < sql.index("detach partition")
    assert sql.index("detach partition") < sql.index(f"attach partition public.\"OBS_20261222\" {BOUND}")
    assert "set statement_timeout = '10s'" in sql and sql.rstrip().endswith("commit;")
    assert "OBS_20261222_retired_20270203" in sql and "> 20000" in sql


def test_swap_refuses_an_unexpected_bound():
    with pytest.raises(fr.Stop):
        fr.swap_sql("OBS_20261222", COLS, "DEFAULT", dt.date(2027, 2, 3), 3)


def test_dropping_a_foreign_key_locks_the_referenced_table_access_exclusive():
    sql = fr.drop_fk_sql('obs_retired."OBS_20261222_retired_20270203"', FK)
    assert "array['public.\"DATASTREAMS\"', 'access exclusive']" in sql
    assert 'alter table obs_retired."OBS_20261222_retired_20270203" drop constraint "OBS_DS_FKEY";' in sql
    assert sql.index("end $lock$") < sql.index("drop constraint")


@pytest.mark.parametrize("rel", ["OBS_20261222_retired_20270203", 'public."OBS_20261222"', '"obs_stage".x'])
def test_foreign_keys_are_dropped_only_in_the_job_s_own_schemas(rel: str):
    with pytest.raises(ValueError):
        fr.drop_fk_sql(rel, FK)


def test_the_refresh_retries_a_batch_in_place_and_commits_outside_the_handler():
    sql = fr.refresh_sql("OBS_20261222")
    assert "exception when deadlock_detected or lock_not_available then" in sql
    assert f"if tries >= {fr.REFRESH_TRIES} then raise; end if;" in sql
    assert sql.index("exception when") < sql.index("commit;")
    assert sql.index("end;\n    end loop;") < sql.index("commit;")  # the commit is after the inner block


def test_grants_use_the_quoted_role_name_once():
    sql = fr.grant_sql("OBS_OLD")
    assert "r.grantee::regrole::text" in sql and "quote_ident" not in sql


def test_catch_up_into_the_keeper_skips_dropped_rows_into_a_target_keeps_all():
    keep = fr.catchup_sql("OBS_20261222", COLS)
    assert 'delete from obs_stage."OBS_20261222_keep" k' in keep and "geo_retention.drop_ds" in keep
    back = fr.catchup_sql("OBS_20261222", COLS, 'obs_retired."OBS_20261222_retired_20270203"')
    assert 'delete from obs_retired."OBS_20261222_retired_20270203" k' in back
    assert 'insert into obs_retired."OBS_20261222_retired_20270203"' in back and "geo_retention.drop_ds" not in back


def test_the_drop_list_freezes_every_place_the_station_is_written():
    sel = fr.drop_ds_select()
    assert "k.site_loc, k.thing_loc" in sel and "in (k.name_loc, k.site_loc, k.thing_loc)" in sel
    kept = fr.newly_kept("OBS_20261222")
    assert "in (x.location_id, x.site_loc, x.thing_loc)" in kept and "x.slice = 'OBS_20261222'" in kept


def test_swap_and_drop_refuse_a_station_that_was_kept_since_the_copy():
    swap = fr.swap_sql("OBS_20261222", COLS, BOUND, dt.date(2027, 2, 3), 3)
    assert f"if exists ({fr.newly_kept('OBS_20261222')}) then" in swap
    assert swap.index("if exists (select distinct") < swap.index("detach partition")
    drop = fr.drop_table_sql("OBS_20261222", "OBS_20261222_retired_20270203", [FK])
    assert f"if exists ({fr.newly_kept('OBS_20261222')}) then" in drop
    assert drop.index("did not lock") < drop.index('drop table obs_retired."OBS_20261222_retired_20270203"')
    assert drop.index("array['geo_retention.keep_stations', 'share']") < drop.index("array['obs_retired.")
    assert drop.index("end $lock$") < drop.index("if exists (select distinct")


FEAT_FK = {"name": "OBS_FEATURE_FKEY",
           "def": 'FOREIGN KEY ("FEATURE_ID") REFERENCES "FEATURES"("ID") ON UPDATE CASCADE ON DELETE CASCADE'}


def test_the_drop_removes_keys_and_table_in_one_transaction_with_the_keep_list_check():
    """Review R1 (12-23): no committed FK drop before the keep-list check, so a station that joins the
    keep list leaves a slice undo can still attach. Parents in the swap's order, then the keep list."""
    drop = fr.drop_table_sql("OBS_20261222", "OBS_20261222_retired_20270203", [FEAT_FK, FK])
    assert "drop constraint" not in drop and drop.count("commit;") == 1
    loop = drop[drop.index("do $lock$"):drop.index("end $lock$")]
    order = ["public.\"DATASTREAMS\"', 'access exclusive", "public.\"FEATURES\"', 'access exclusive",
             "geo_retention.keep_stations', 'share", "obs_retired.\"OBS_20261222_retired_20270203\"', 'access exclusive"]
    assert [loop.index(o) for o in order] == sorted(loop.index(o) for o in order)
    assert "confrelid not in ('public.\"DATASTREAMS\"'::regclass, 'public.\"FEATURES\"'::regclass)" in drop
    assert drop.index("is now on the keep list") < drop.index("drop table")


def test_a_drop_needs_a_clean_per_source_check():
    assert "run refresh" in fr.compare_problem(None)
    assert "run refresh" in fr.compare_problem({})
    assert "run undo" in fr.compare_problem({"diff": [{"source": "GEO_KNMI", "retired": 5, "new": 4}],
                                             "dropped_in_new": 0})
    assert "run undo" in fr.compare_problem({"diff": [], "dropped_in_new": 3})
    assert fr.compare_problem(CLEAN) is None


def test_undo_has_the_change_cap():
    sql = fr.undo_sql("OBS_20261222", COLS, "OBS_20261222_retired_20270203", {}, BOUND, dt.date(2027, 2, 4), 3)
    assert f"> {fr.CHANGED_CAP}" in sql and sql.index("end $check$") < sql.index("detach partition")


def test_clean_refuses_a_stage_table_that_still_has_foreign_keys():
    sql = fr.clean_sql("OBS_20261222", ["OBS_20261222_undone_20270204"], "undone", False)
    assert sql.index("still has foreign keys") < sql.index('drop table obs_stage."OBS_20261222_undone_20270204"')


def test_max_keep_counts_only_syncs_since_the_newest_sign_off():
    assert "finished_at >= coalesce((select max(signed_at) from geo_retention.signoff), '-infinity')" in fr.STATE_QUERY


def test_refresh_runs_without_statement_timeout_and_commits_per_batch():
    sql = fr.refresh_sql("OBS_20261222")
    assert "set statement_timeout = 0;" in sql and "commit;" in sql and "for update" not in sql.lower()


def test_undo_restores_index_names_and_attaches_with_the_old_bound():
    sql = fr.undo_sql("OBS_20261222", COLS, "OBS_20261222_retired_20270203",
                      {"OBS_20261222_pkey_r20270203": "OBS_20261222_pkey"}, BOUND, dt.date(2027, 2, 4), 3)
    assert 'alter index obs_retired."OBS_20261222_pkey_r20270203" rename to "OBS_20261222_pkey";' in sql
    assert sql.index("rename to \"OBS_20261222_undone_20270204\"") < sql.index("set schema public")
    assert f"attach partition public.\"OBS_20261222\" {BOUND}" in sql


def test_clean_never_touches_a_swapped_run():
    assert "in ('swapped', 'dropped')" in fr.clean_sql("OBS_20261222", [], "copying", True)


CLEAN = {"diff": [], "kept": {"GEO_KNMI": 1000}, "dropped_in_new": 0, "retired_rows": 2000,
         "retired_bytes": 10 * 1024**3, "new_bytes": 1024**3}


# ------------------------------------------------------------------------------- status

def fails(out: dict[str, Any]) -> list[tuple[str | None, str | None, str]]:
    return [(e["slice"], e["command"], e["fail"]) for e in out.get("unresolved", [])]


def test_status_carry_forward():
    first = fr.carry_forward({"result": "STOP", "message": "no sign-off"}, {})
    assert first["first_run"] and first["last_progress"] is None and "unresolved" not in first
    dry = fr.carry_forward({"result": "DRYRUN", "message": "x"}, first)
    assert fails(dry) == [(None, None, "STOP: no sign-off")]
    again = fr.carry_forward({"result": "DRYRUN", "message": "x"}, dry)
    assert fails(again) == [(None, None, "STOP: no sign-off")]
    ok = fr.carry_forward({"result": "OK", "message": "y"}, again)
    assert "unresolved" not in ok and ok["last_progress"]


def test_a_clean_dry_run_of_auto_or_report_clears_a_failure_one_of_a_change_does_not():
    failed = fr.carry_forward({"result": "STOP", "message": "no sign-off", "command": "report"}, {})
    for command in ("auto", "report"):
        out = fr.carry_forward({"result": "DRYRUN", "message": "x", "command": command}, failed)
        assert "unresolved" not in out, command
    for command in ("copy", "swap", "drop", "undo", "clean", "refresh"):
        out = fr.carry_forward({"result": "DRYRUN", "message": "x", "command": command}, failed)
        assert fails(out) == [(None, "report", "STOP: no sign-off")], command
    assert fails(fr.carry_forward({"result": "SKIP", "message": "q", "command": "auto"}, failed))
    # auto's own failure before it reached a week needs auto: a report's clean dry run keeps it
    auto = fr.carry_forward({"result": "STOP", "message": "no sign-off", "command": "auto"}, {})
    assert fails(fr.carry_forward({"result": "DRYRUN", "message": "x", "command": "report"}, auto))
    assert "unresolved" not in fr.carry_forward({"result": "DRYRUN", "message": "x", "command": "auto"}, auto)


def outcome(result: str, command: str, slice_: str | None, slices: Sequence[str] = (), message: str = "m") -> dict[str, Any]:
    return {"result": result, "message": message, "command": command, "slice": slice_,
            "slices": list(slices) or ([slice_] if slice_ else [])}


def test_a_success_on_another_week_keeps_a_failure_of_its_own_week():
    drop_a = fr.carry_forward(outcome("STOP", "drop", "OBS_20261222", message="sync is fail"), {})
    for other in (outcome("OK", "report", "OBS_20261229"), outcome("DRYRUN", "report", "OBS_20261229"),
                  outcome("NOOP", "clean", None), outcome("SKIP", "drop", "OBS_20261222"),
                  outcome("DRYRUN", "auto", "OBS_20270105"), outcome("DRYRUN", "report", "OBS_20261222")):
        out = fr.carry_forward(other, drop_a)
        assert fails(out) == [("OBS_20261222", "drop", "STOP: sync is fail")], other
        assert fails(fr.carry_forward(outcome("OK", "report", "OBS_20261229"), out))  # and stays
    assert "unresolved" not in fr.carry_forward(outcome("OK", "drop", "OBS_20261222"), drop_a)
    # auto's own failure on a week clears only when a run covers that week again
    auto_a = fr.carry_forward(outcome("STOP", "auto", "OBS_20261222"), {})
    assert fails(fr.carry_forward(outcome("NOOP", "auto", None), auto_a))
    assert "unresolved" not in fr.carry_forward(
        outcome("OK", "auto", "OBS_20270105", ["OBS_20261222", "OBS_20270105"]), auto_a)
    # auto's failure before it reached a week: a report of one week or a clean does not clear it, auto does
    auto_none = fr.carry_forward(outcome("FAIL", "auto", None), {})
    assert fails(fr.carry_forward(outcome("DRYRUN", "report", "OBS_20261229"), auto_none))
    assert fails(fr.carry_forward(outcome("NOOP", "clean", None), auto_none))
    assert "unresolved" not in fr.carry_forward(outcome("NOOP", "auto", None), auto_none)


def test_every_week_keeps_its_own_failure():
    """Review H1 (12-23): a failure on week B no longer replaces week A's, B's success clears only B's,
    and a clean dry run of auto never clears a failed undo, swap or drop."""
    a = fr.carry_forward(outcome("FAIL", "undo", "OBS_20261222", message="undo failed"), {})
    b = fr.carry_forward(outcome("STOP", "copy", "OBS_20261229", message="disk"), a)
    after = fr.carry_forward(outcome("SKIP", "auto", None), b)
    assert fails(after) == [("OBS_20261222", "undo", "FAIL: undo failed"), ("OBS_20261229", "copy", "STOP: disk")]
    b_ok = fr.carry_forward(outcome("DRYRUN", "report", "OBS_20261229"), after)
    assert fails(b_ok) == [("OBS_20261222", "undo", "FAIL: undo failed")]
    dry = fr.carry_forward(outcome("DRYRUN", "auto", "OBS_20261222", ["OBS_20261222"]), b_ok)
    assert fails(dry) == [("OBS_20261222", "undo", "FAIL: undo failed")]
    # a new failure of another command on the same week is kept next to the undo's
    rep = fr.carry_forward(outcome("SKIP", "auto", None), fr.carry_forward(outcome("STOP", "report", "OBS_20261222"), dry))
    assert [f[:2] for f in fails(rep)] == [("OBS_20261222", "report"), ("OBS_20261222", "undo")]
    assert "unresolved" not in fr.carry_forward(outcome("OK", "undo", "OBS_20261222"), rep)


def test_the_status_names_every_week_auto_worked_on(env: dict[str, Any]):
    (env["dir"] / "upkeep.conf").write_text("retention_execute = on\n")
    dropped = dict(swapped_run(), state="dropped")
    fake = FakeRun(states=[with_run(swapped_run()), with_run(swapped_run()), good_state(runs=[dropped])], fks=[FK])
    go(env, fake, "auto", "--record")
    assert status(env)["slices"][0] == "OBS_20261222"


def test_conf_reads_retention_execute(tmp_path: Path):
    conf = tmp_path / "c.conf"
    conf.write_text("# G8\nretention_execute = on  # owner 2027-03\n")
    assert fr.read_conf(conf)["retention_execute"] == "on"
    assert fr.read_conf(tmp_path / "missing") == {}


# ---------------------------------------------------------------------------- the flow

REPORT = {"rows": [{"source": "GEO_SensorCommunity", "week": "2026-12-22", "keep_rows": 100, "drop_rows": 900},
                   {"source": "GEO_KNMI", "week": "2026-12-22", "keep_rows": 1000, "drop_rows": 0}],
          "drop_ds": 6900, "drop_stations": 1780, "bound": BOUND, "bytes": 10 * 1024**3, "heap_bytes": 8 * 1024**3}


class FakeRun:
    """Answers the read queries the way the server would; any other SQL counts as a write."""

    def __init__(self, state: dict[str, Any] | None = None, *, states: Sequence[dict[str, Any]] = (),
                 kept: Sequence[str] = (), fks: Sequence[dict[str, str]] = (), compare: dict[str, Any] | None = None,
                 shape_: dict[str, Any] | None = None, fail_on: dict[str, str] | None = None) -> None:
        # successive STATE_QUERY answers; the last one repeats
        self.states = list(states) or [state or good_state()]
        self.kept, self.fks, self.compare = list(kept), list(fks), compare if compare is not None else CLEAN
        self.shape = shape_ or shape()
        self.fail_on = dict(fail_on or {})  # a write containing the key fails with psql's stderr (value)
        self.calls: list[str] = []
        self.writes: list[str] = []

    @property
    def state(self) -> dict[str, Any]:
        return self.states[0]

    def __call__(self, command: Sequence[str], stdin: str, timeout: float) -> subprocess.CompletedProcess[str]:
        command = list(command)

        def ok(out: str) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(command, 0, out, "")

        if command[:2] == ["docker", "inspect"]:
            return ok("true|healthy|2000-01-01T00:00:00Z\n")
        self.calls.append(stdin)
        if stdin == fr.SCHEMA_QUERY:
            return ok("t")
        if stdin == fr.STATE_QUERY:
            return ok(json.dumps(self.states.pop(0) if len(self.states) > 1 else self.states[0]))
        if stdin == fp.CATALOG_QUERY:
            return ok(catalog())
        if stdin == fp.PRECHECK_QUERY:
            return ok(json.dumps({"pg_dump": 0, "liquibase_table": True, "now": 0}))
        if stdin == fp.LIQUIBASE_QUERY:
            return ok("f")
        if stdin == fr.COLS_QUERY:
            return ok(json.dumps(COLS))
        if "isolation level repeatable read read only" in stdin and "dropset" in stdin:
            return ok(json.dumps(REPORT, indent=1))  # json_agg output spans lines
        if stdin.startswith("select coalesce(json_agg(n.location_id"):
            return ok(json.dumps(self.kept))
        if stdin.startswith("select coalesce(json_agg(json_build_object('name', conname"):
            return ok(json.dumps(self.fks))
        if stdin.startswith("select json_build_object('src_indexes'"):
            return ok(json.dumps(self.shape))
        if "'dropped_in_new'" in stdin:
            return ok(json.dumps(self.compare))
        for needle, stderr in self.fail_on.items():
            if needle in stdin:
                return subprocess.CompletedProcess(command, 3, "", stderr)  # rolled back: nothing written
        self.writes.append(stdin)
        return ok("")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setitem(sys.modules, "fcntl", types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=lambda f, flags: None))
    monkeypatch.setattr(fr.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=200 * 1024**3))
    return {"dir": tmp_path, "args": ["--state-dir", str(tmp_path), "--status-file", str(tmp_path / "retention.json"),
                                      "--lock-file", str(tmp_path / "lock"), "--conf", str(tmp_path / "upkeep.conf"),
                                      "--data-path", str(tmp_path)]}


def go(env: dict[str, Any], fake: FakeRun, *argv: str) -> int:
    rc: int = fr.main([*argv, *env["args"]], run=fake, clock=lambda: NOW)
    return rc


def status(env: dict[str, Any]) -> dict[str, Any]:
    return dict(json.loads((env["dir"] / "retention.json").read_text()))


def test_quiet_hours_skip_before_the_database(env: dict[str, Any]):
    fake = FakeRun()
    assert go(env, fake, "copy", "--slice", "OBS_20261222", "--execute", "--now", "2027-02-03T03:00:00Z",
              "--rehearsal", "--container", "frost-parttest-db") == 0
    assert fake.calls == [] and status(env)["result"] == "SKIP"


@pytest.mark.parametrize("argv", [["copy", "--slice", "OBS_20261222", "--execute"], ["drop", "--slice", "OBS_OLD", "--execute"],
                                  ["auto", "--record"]])
def test_now_with_a_change_needs_rehearsal(env: dict[str, Any], argv: list[str]):
    (env["dir"] / "upkeep.conf").write_text("retention_execute = on\n")
    fake = FakeRun()
    assert go(env, fake, *argv, "--now", "2027-03-01T10:00:00Z") == 1
    assert fake.calls == [] and "--rehearsal" in status(env)["message"]


def test_now_needs_rehearsal_even_for_a_dry_run(env: dict[str, Any]):
    """A pretend date would name the report file and make it the newest report on production."""
    fake = FakeRun()
    assert go(env, fake, "report", "--slice", "OBS_20261222", "--record", "--now", "2027-03-01T10:00:00Z") == 1
    assert fake.calls == [] and "--now needs --rehearsal" in status(env)["message"]
    assert not list(env["dir"].glob("report-*.json"))
    ok = FakeRun()
    assert go(env, ok, "auto", "--record", "--now", "2027-02-03T10:00:00Z", "--rehearsal",
              "--container", "frost-parttest-db") == 0
    assert status(env)["result"] == "DRYRUN" and ok.writes == []


def test_rehearsal_is_refused_on_the_production_container(env: dict[str, Any]):
    fake = FakeRun()
    assert go(env, fake, "auto", "--record", "--now", "2027-02-03T10:00:00Z", "--rehearsal") == 1
    assert fake.calls == [] and "not frost-frost-db-1" in status(env)["message"]


def test_changing_commands_need_a_slice(env: dict[str, Any]):
    assert go(env, FakeRun(), "swap", "--execute") == 1
    assert "needs --slice" in status(env)["message"]


def test_report_writes_its_file_and_changes_nothing(env: dict[str, Any]):
    fake = FakeRun()
    assert go(env, fake, "report", "--slice", "OBS_20261222") == 0
    rep = json.loads((env["dir"] / "report-OBS_20261222-20270203.json").read_text())
    assert rep["keep_rows"] == 1100 and rep["drop_rows"] == 900 and rep["problems"] == [] and rep["eligible"]
    assert fake.writes == []
    assert not (env["dir"] / "retention.json").exists()  # a report writes the status only with --record


def test_a_report_with_problems_stops_and_is_recorded(env: dict[str, Any]):
    assert go(env, FakeRun(good_state(signoff=None)), "report", "--slice", "OBS_20261222", "--record") == 1
    assert status(env)["result"] == "STOP" and "signed off" in status(env)["message"]


def test_a_report_that_stopped_on_the_sc_count_is_not_the_next_baseline(env: dict[str, Any]):
    """Review R2 (12-23): re-running the report must not clear a jump in the SC datastream count;
    only --accept-sc-count (a person checked it) makes the new count the baseline."""
    (env["dir"] / "report-OBS_20261215-20270127.json").write_text(json.dumps(
        {"slice": "OBS_20261215", "time": "2027-01-27T09:45:00+00:00", "sc_ds": 6996, "sc_baseline": True}))
    jumped = good_state(sc_ds=8000)
    for _ in range(2):
        assert go(env, FakeRun(jumped), "report", "--slice", "OBS_20261222") == 1
        rep = json.loads((env["dir"] / "report-OBS_20261222-20270203.json").read_text())
        assert rep["sc_baseline"] is False and "8000 SC datastreams against 6996" in rep["problems"][0]
    assert go(env, FakeRun(jumped), "report", "--slice", "OBS_20261222", "--accept-sc-count") == 0
    rep = json.loads((env["dir"] / "report-OBS_20261222-20270203.json").read_text())
    assert rep["sc_baseline"] is True and rep["sc_accepted"] is True and rep["problems"] == []
    assert go(env, FakeRun(jumped), "report", "--slice", "OBS_20261222") == 0


def test_accept_sc_count_is_for_reports_only(env: dict[str, Any]):
    fake = FakeRun()
    assert go(env, fake, "copy", "--slice", "OBS_20261222", "--execute", "--accept-sc-count") == 1
    assert "report only" in status(env)["message"] and fake.calls == []


def test_a_dry_run_copy_reads_only(env: dict[str, Any]):
    assert go(env, FakeRun(), "report", "--slice", "OBS_20261222") == 0
    fake = FakeRun()
    assert go(env, fake, "copy", "--slice", "OBS_20261222") == 0
    assert fake.writes == [] and not (env["dir"] / "retention.json").exists()


def test_copy_needs_a_recent_report(env: dict[str, Any]):
    fake = FakeRun()
    assert go(env, fake, "copy", "--slice", "OBS_20261222", "--execute") == 1
    assert "run report first" in status(env)["message"] and fake.writes == []


def test_copy_stops_while_another_slice_waits_for_its_swap(env: dict[str, Any]):
    st = good_state(runs=[{"slice": "OBS_20261229", "state": "copied"}])
    fake = FakeRun(st)
    assert go(env, fake, "copy", "--slice", "OBS_20261222", "--execute") == 1
    assert status(env)["result"] == "STOP" and fake.writes == []


def test_copy_of_a_too_young_week_does_nothing(env: dict[str, Any]):
    fake = FakeRun()
    assert go(env, fake, "copy", "--slice", "OBS_20270105", "--execute") == 0
    assert status(env)["result"] == "NOOP" and fake.writes == []


def test_the_cron_before_g8_reports_on_the_oldest_due_week_never_obs_old(env: dict[str, Any]):
    fake = FakeRun()
    assert go(env, fake, "auto", "--record") == 0
    st = status(env)
    assert st["result"] == "DRYRUN" and st["slice"] == "OBS_20261222" and fake.writes == []


def test_the_cron_fails_while_a_copy_is_unfinished(env: dict[str, Any]):
    fake = FakeRun(good_state(runs=[{"slice": "OBS_20261222", "state": "copying"}]))
    assert go(env, fake, "auto", "--record") == 1
    assert "run clean" in status(env)["message"]


def test_the_cron_runs_a_recorded_auto_on_tuesday_outside_the_quiet_hours():
    """The cron line must stay a recorded `auto`: before G8 that is a dry run. --execute there would copy and swap
    without the owner, and a time inside 02:45-06:30 would only ever SKIP."""
    lines = [ln for ln in (SCRIPT.parent / "frost-retention.cron").read_text().splitlines()
             if ln.strip() and not ln.startswith(("#", "PATH="))]
    assert len(lines) == 1
    minute, hour, dom, month, dow, user, command, *rest = lines[0].split()
    assert (minute, hour, dom, month, dow, user) == ("45", "9", "*", "*", "2", "root")
    assert command == "/usr/local/sbin/frost-retention" and rest[:2] == ["auto", "--record"]
    assert "--execute" not in rest


# ------------------------------------------------------------------ drop, undo, clean, auto

RET = "OBS_20261222_retired_20270120"


def swapped_run(compare: dict[str, Any] | None = CLEAN, **over: Any) -> dict[str, Any]:
    r = {"slice": "OBS_20261222", "state": "swapped", "bound_expr": BOUND, "swapped": t("2027-01-20").timestamp(),
         "retired_as": RET, "renamed": {"OBS_20261222_pkey_r20270120": "OBS_20261222_pkey"},
         "counts": {"compare": compare} if compare is not None else {}}
    r.update(over)
    return r


def with_run(r: dict[str, Any], **over: Any) -> dict[str, Any]:
    return good_state(runs=[r], retired=[r["retired_as"]] if r.get("state") == "swapped" else [], **over)


def index_of(writes: list[str], needle: str) -> int:
    hits = [i for i, w in enumerate(writes) if needle in w]
    assert len(hits) == 1, (needle, hits)
    return hits[0]


def test_drop_removes_the_table_with_its_keys_then_the_log(env: dict[str, Any]):
    fake = FakeRun(with_run(swapped_run()), fks=[FK])
    assert go(env, fake, "drop", "--slice", "OBS_20261222", "--execute") == 0
    assert status(env)["result"] == "OK" and f"obs_retired.{RET} dropped" in status(env)["message"]
    w = fake.writes
    assert not [x for x in w if "drop constraint" in x]
    counts = index_of(w, "update geo_retention.runs set counts")
    table = index_of(w, f'drop table obs_retired."{RET}"')
    log = index_of(w, "state = 'dropped'")
    assert counts < table < log == len(w) - 1
    assert "array['public.\"DATASTREAMS\"', 'access exclusive']" in w[table]


def test_a_station_kept_during_the_drop_stops_it_with_the_keys_still_in_place(env: dict[str, Any]):
    """Review R1: the in-transaction check fires, the transaction rolls back, nothing was committed
    before it, so undo can still put the slice back."""
    err = "ERROR:  P0001: a station of the drop list is now on the keep list: run undo\n"
    fake = FakeRun(with_run(swapped_run()), fks=[FK], fail_on={f'drop table obs_retired."{RET}"': err})
    assert go(env, fake, "drop", "--slice", "OBS_20261222", "--execute") == 1
    st = status(env)
    assert st["result"] == "STOP" and "joined the keep list just now: run undo" in st["message"]
    assert [x for x in fake.writes if "update geo_retention.runs set counts" not in x] == []


def test_a_dry_run_drop_changes_nothing(env: dict[str, Any]):
    fake = FakeRun(with_run(swapped_run()), fks=[FK])
    assert go(env, fake, "drop", "--slice", "OBS_20261222") == 0
    assert fake.writes == [] and not (env["dir"] / "retention.json").exists()


def test_drop_waits_for_its_days_and_a_swapped_run(env: dict[str, Any]):
    young = FakeRun(with_run(swapped_run(swapped=t("2027-01-30").timestamp())))
    assert go(env, young, "drop", "--slice", "OBS_20261222", "--execute") == 0
    assert status(env)["result"] == "NOOP" and young.writes == []
    copied = FakeRun(with_run(swapped_run(state="copied")))
    assert go(env, copied, "drop", "--slice", "OBS_20261222", "--execute") == 1
    assert status(env)["result"] == "STOP" and copied.writes == []


def test_drop_stops_when_a_dropped_station_is_kept_now(env: dict[str, Any]):
    fake = FakeRun(with_run(swapped_run()), kept=["10005"], fks=[FK])
    assert go(env, fake, "drop", "--slice", "OBS_20261222", "--execute") == 1
    assert status(env)["result"] == "STOP" and "10005" in status(env)["message"] and "run undo" in status(env)["message"]
    assert fake.writes == []


@pytest.mark.parametrize("over, expect", [
    ({"sync": {"run_id": 8, "status": "fail", "reason": "platform cutover", "finished": NOW.timestamp(),
               "n_keep": 5, "fullrate_ds": 20, "n_mismatch": 0}}, "is fail"),
    ({"sync": {"run_id": 7, "status": "ok", "reason": None, "finished": (NOW - dt.timedelta(hours=40)).timestamp(),
               "n_keep": 5, "fullrate_ds": 20, "n_mismatch": 0}}, "older than 36 h"),
    ({"sync": None}, "no keep-list sync"),
])
def test_drop_stops_on_a_failed_or_stale_keep_list_sync(env: dict[str, Any], over: dict[str, Any], expect: str):
    """The drop is the one step that cannot be undone: it must obey the same keep-list rules as copy and swap."""
    fake = FakeRun(with_run(swapped_run(), **over), fks=[FK])
    assert go(env, fake, "drop", "--slice", "OBS_20261222", "--execute") == 1
    assert status(env)["result"] == "STOP" and expect in status(env)["message"] and fake.writes == []
    (env["dir"] / "upkeep.conf").write_text("retention_execute = on\n")
    cron = FakeRun(with_run(swapped_run(), **over), fks=[FK])
    assert go(env, cron, "auto", "--record") == 1
    assert status(env)["result"] == "STOP" and cron.writes == []


def test_drop_stops_without_a_recorded_per_source_check(env: dict[str, Any]):
    fake = FakeRun(with_run(swapped_run(compare=None)), fks=[FK])
    assert go(env, fake, "drop", "--slice", "OBS_20261222", "--execute") == 1
    assert "run refresh" in status(env)["message"] and fake.writes == []


def test_drop_checks_the_sources_again_just_before(env: dict[str, Any]):
    bad = dict(CLEAN, diff=[{"source": "GEO_KNMI", "retired": 1000, "new": 999}])
    fake = FakeRun(with_run(swapped_run()), fks=[FK], compare=bad)
    assert go(env, fake, "drop", "--slice", "OBS_20261222", "--execute") == 1
    assert status(env)["result"] == "STOP" and "run undo" in status(env)["message"]
    assert len(fake.writes) == 1 and "set counts" in fake.writes[0]  # only the check is recorded


def test_an_interrupted_drop_is_recorded(env: dict[str, Any]):
    st = good_state(runs=[swapped_run()], retired=[])  # the table is gone, the run still says swapped
    fake = FakeRun(st)
    assert go(env, fake, "drop", "--slice", "OBS_20261222") == 0
    assert fake.writes == []
    assert go(env, fake, "drop", "--slice", "OBS_20261222", "--execute") == 0
    assert status(env)["result"] == "OK" and "interrupted drop" in status(env)["message"]
    assert len(fake.writes) == 1 and "state = 'dropped'" in fake.writes[0]


class TimesOut(FakeRun):
    """psql gives no answer to the SQL that contains ``needle``."""

    def __init__(self, needle: str, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.needle = needle

    def __call__(self, command: Sequence[str], stdin: str, timeout: float) -> subprocess.CompletedProcess[str]:
        if self.needle in stdin:
            self.writes.append(stdin)
            raise subprocess.TimeoutExpired(list(command), timeout)
        return super().__call__(command, stdin, timeout)


def test_a_psql_timeout_is_an_unclear_ending_never_retried():
    db = fr.Db("frost-parttest-db", TimesOut("select 1"), sleep=lambda s: None)
    with pytest.raises(fr.SqlError) as err:
        db.retried("x", "select 1;")
    assert not err.value.rolled_back and "may still be running" in str(err.value)
    assert len(db.run_.writes) == 1  # type: ignore[attr-defined]


def test_a_swap_that_times_out_is_checked_in_the_catalog(env: dict[str, Any]):
    copied = {"slice": "OBS_20261222", "state": "copied", "bound_expr": BOUND}
    st = good_state(runs=[copied], stage=["OBS_20261222_keep"])
    fake = TimesOut("detach partition", st)
    assert go(env, fake, "swap", "--slice", "OBS_20261222", "--execute") == 1
    msg = status(env)["message"]
    assert status(env)["result"] == "FAIL" and "ended unclearly" in msg and "state is copied" in msg
    assert "nothing changed" not in msg
    assert sum("detach partition" in w for w in fake.writes) == 1  # not retried


def test_undo_catches_up_into_the_retired_slice_then_swaps_back(env: dict[str, Any]):
    undone = dict(swapped_run(), state="undone")
    fake = FakeRun(states=[with_run(swapped_run()), good_state(runs=[undone])])
    assert go(env, fake, "undo", "--slice", "OBS_20261222", "--execute") == 0
    st = status(env)
    assert st["result"] == "OK" and "undone" in st["message"] and "OBS_20261222_undone_20270203" in st["message"]
    w = fake.writes
    catch = index_of(w, f'delete from obs_retired."{RET}" k using caught')
    undo = index_of(w, "state = 'undone'")
    assert catch < undo < index_of(w, 'analyze public."OBSERVATIONS"') < index_of(w, "do $refresh$")


@pytest.mark.parametrize("after, result, expect", [
    ("undone", "OK", "OBS_20261222_undone_20270203"),
    ("swapped", "FAIL", "ended unclearly"),
])
def test_an_undo_that_times_out_is_checked_in_the_catalog(env: dict[str, Any], after: str, result: str, expect: str):
    """Review R3 (12-23): like swap, an undo whose connection is lost reads the state again instead of
    reporting "nothing changed"; when it did commit, the follow-up (analyze + refresh) still runs."""
    later = good_state(runs=[dict(swapped_run(), state=after)])
    fake = TimesOut("state = 'undone'", states=[with_run(swapped_run()), later])
    assert go(env, fake, "undo", "--slice", "OBS_20261222", "--execute") == (0 if result == "OK" else 1)
    st = status(env)
    assert st["result"] == result and expect in st["message"] and "nothing changed" not in st["message"]
    assert sum("state = 'undone'" in w for w in fake.writes) == 1  # not retried
    assert any('analyze public."OBSERVATIONS"' in w for w in fake.writes) == (result == "OK")


@pytest.mark.parametrize("change, expect", [
    ({"keeper_checks": []}, "no bound CHECK"),
    ({"keeper_fks": []}, "lacks the parent's foreign keys"),
])
def test_undo_refuses_a_retired_slice_attach_would_scan(env: dict[str, Any], change: dict[str, Any], expect: str):
    fake = FakeRun(with_run(swapped_run()), shape_=shape(**change))
    assert go(env, fake, "undo", "--slice", "OBS_20261222", "--execute") == 1
    assert status(env)["result"] == "FAIL" and expect in status(env)["message"] and fake.writes == []


def test_clean_drops_the_stage_table_s_foreign_keys_first(env: dict[str, Any]):
    undone = dict(swapped_run(), state="undone")
    fake = FakeRun(good_state(runs=[undone], stage=["OBS_20261222_undone_20270203"]), fks=[FK])
    assert go(env, fake, "clean", "--execute") == 0
    w = fake.writes
    fk = index_of(w, 'alter table obs_stage."OBS_20261222_undone_20270203" drop constraint "OBS_DS_FKEY"')
    assert fk < index_of(w, 'drop table obs_stage."OBS_20261222_undone_20270203"')


def test_clean_without_a_slice_leaves_a_copy_that_waits_for_its_swap(env: dict[str, Any]):
    copied = {"slice": "OBS_20261229", "state": "copied", "bound_expr": BOUND}
    st = good_state(runs=[copied], stage=["OBS_20261229_keep"], log_triggers=["OBS_20261229"])
    fake = FakeRun(st)
    assert go(env, fake, "clean", "--execute") == 0
    assert status(env)["result"] == "NOOP" and "OBS_20261229 waits for its swap" in status(env)["message"]
    assert fake.writes == []
    by_name = FakeRun(st)
    assert go(env, by_name, "clean", "--slice", "OBS_20261229", "--execute") == 0
    assert status(env)["result"] == "OK" and any('drop table obs_stage."OBS_20261229_keep"' in w for w in by_name.writes)


def test_the_cron_before_g8_holds_an_undone_week(env: dict[str, Any]):
    fake = FakeRun(good_state(runs=[dict(swapped_run(), state="undone")]))
    assert go(env, fake, "auto", "--record") == 0
    st = status(env)
    assert st["result"] == "NOOP" and "held" in st["message"] and "OBS_20261222" in st["message"]
    assert fake.writes == []


def test_the_cron_after_g8_drops_a_due_week(env: dict[str, Any]):
    (env["dir"] / "upkeep.conf").write_text("retention_execute = on\n")
    dropped = dict(swapped_run(), state="dropped")
    fake = FakeRun(states=[with_run(swapped_run()), with_run(swapped_run()), good_state(runs=[dropped])], fks=[FK])
    assert go(env, fake, "auto", "--record") == 0
    st = status(env)
    assert st["result"] == "OK" and f"obs_retired.{RET} dropped" in st["message"] and "no week is due" in st["message"]
    assert any(f'drop table obs_retired."{RET}"' in w for w in fake.writes)


def test_the_cron_after_g8_refreshes_first_when_no_check_is_recorded(env: dict[str, Any]):
    (env["dir"] / "upkeep.conf").write_text("retention_execute = on\n")
    bare = with_run(swapped_run(compare=None))
    fake = FakeRun(states=[bare, bare, with_run(swapped_run()), good_state(runs=[dict(swapped_run(), state="dropped")])],
                   fks=[FK])
    assert go(env, fake, "auto", "--record") == 0
    w = fake.writes
    assert index_of(w, "do $refresh$") < index_of(w, f'drop table obs_retired."{RET}"')


def test_a_stop_in_the_cron_keeps_what_it_did_before(env: dict[str, Any]):
    (env["dir"] / "upkeep.conf").write_text("retention_execute = on\n")
    bare = with_run(swapped_run(compare=None))
    fake = FakeRun(states=[bare, bare, with_run(swapped_run())], kept=["10005"])
    assert go(env, fake, "auto", "--record") == 1
    st = status(env)
    assert st["result"] == "STOP" and st["message"].startswith("time ranges refreshed") and "10005" in st["message"]


def test_the_cron_after_g8_swaps_a_copied_week(env: dict[str, Any]):
    (env["dir"] / "upkeep.conf").write_text("retention_execute = on\n")
    copied = good_state(runs=[{"slice": "OBS_20261222", "state": "copied", "bound_expr": BOUND, "swapped": None,
                               "retired_as": None, "renamed": None, "counts": {}}], stage=["OBS_20261222_keep"])
    after = with_run(swapped_run(swapped=NOW.timestamp(), retired_as="OBS_20261222_retired_20270203", counts={}))
    fake = FakeRun(states=[copied, copied, copied, after])
    assert go(env, fake, "auto", "--record") == 0
    st = status(env)
    assert st["result"] == "OK" and "OBS_20261222 swapped" in st["message"]
    w = fake.writes
    assert (index_of(w, "state = 'swapped'") < index_of(w, '_bound" check') < index_of(w, "do $refresh$")
            < index_of(w, "set counts"))
