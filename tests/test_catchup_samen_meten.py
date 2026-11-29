"""scripts/catchup_samen_meten.py: which observations it pushes, the record, verification and revert.

Fakes stand in for RIVM (the source's discovery and client), the connector's client (its datastream map and
push_observations) and the FROST reader. No network.
"""

from __future__ import annotations

import asyncio
import csv
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from scripts import catchup_samen_meten as catchup

START, END = "2026-11-25T00:00:00Z", "2026-11-25T04:00:00Z"


def _t(hour: int) -> datetime:
    return datetime(2026, 11, 25, hour, tzinfo=UTC)


def _obs(hour: int, value: float | None = 7.0) -> dict[str, Any]:
    return {"phenomenonTime": f"2026-11-25T{hour:02d}:00:00.000Z", "result": value}


class _RivmClient:
    """RIVM: `failing` datastreams always fail, `flaky` ones fail on their first request only."""

    def __init__(self, series: dict[int, list[dict[str, Any]]], failing: set[int] | None = None,
                 flaky: set[int] | None = None) -> None:
        self.series, self.failing, self.flaky = series, failing or set(), set(flaky or ())

    async def get(self, path: str, params: dict | None = None) -> dict:
        ds = int(path.split("(")[1].split(")")[0])
        if ds in self.failing:
            raise RuntimeError("RIVM 502")
        if ds in self.flaky:
            self.flaky.discard(ds)
            raise TimeoutError
        return {"value": self.series.get(ds, [])}


class _Source:
    """Two RIVM Things: 12507 (pm2_5 on RIVM datastream 43002) and 9205 (temperature on 41000, no FROST datastream)."""

    def __init__(self, series: dict[int, list[dict[str, Any]]], failing: set[int] | None = None,
                 flaky: set[int] | None = None) -> None:
        self._discovered_things = {
            12507: {"name": "LTD_94963", "lat": 52.0, "lon": 4.3,
                    "datastreams": [{"ds_id": 43002, "observed_property": "pm2_5"}]},
            9205: {"name": "HLL_hl_device_243", "lat": 52.1, "lon": 4.4,
                   "datastreams": [{"ds_id": 41000, "observed_property": "temperature"}]},
        }
        self._client = _RivmClient(series, failing, flaky)

    async def _discover_things(self) -> None:
        raise AssertionError("discovered already")


class _Map:
    def __init__(self, mapping: dict[str, str]) -> None:
        self.mapping = mapping

    def snapshot(self) -> dict[str, str]:
        return dict(self.mapping)


class _Frost:
    def __init__(self, times: dict[str, set[datetime]]) -> None:
        self.store = times
        self.deleted: list[Any] = []

    def times(self, ds: str, start: datetime, end: datetime) -> set[datetime]:
        return {t for t in self.store.get(ds, set()) if start <= t < end}

    def ids_at(self, ds: str, when: datetime) -> list[Any]:
        return [f"{ds}@{when:%H}"] if when in self.store.get(ds, set()) else []

    def delete(self, obs_id: Any) -> None:
        self.deleted.append(obs_id)


class _Client:
    """The connector's client: its datastream map, and push_observations writing into the fake FROST."""

    def __init__(self, frost: _Frost, record: Path | None = None, *, lands: bool = True) -> None:
        self._datastream_ids = _Map({"sm-12507::pm2_5": "4231"})
        self.frost, self.record, self.lands = frost, record, lands
        self.pushed: list[Any] = []
        self.unrecorded: list[datetime] = []
        self.warmed = False

    def warm_datastream_cache(self) -> int:
        self.warmed = True
        return 1

    def push_observations(self, readings: list[Any], *, source: str) -> dict[str, Any]:
        if self.record is not None:
            recorded = {r["phenomenon_time"] for r in csv.DictReader(self.record.open(encoding="utf-8"))}
            self.unrecorded += [r.timestamp for r in readings if catchup._iso(r.timestamp) not in recorded]
        self.pushed += readings
        if self.lands:
            self.frost.store.setdefault("4231", set()).update(r.timestamp for r in readings)
        return {"total_sent": len(readings)}


def _run(argv: list[str], *, series: dict[int, list] | None = None, frost_times: set[datetime] | None = None,
         record: Path | None = None, lands: bool = True, failing: set[int] | None = None,
         flaky: set[int] | None = None) -> tuple[int, _Client, _Frost]:
    frost = _Frost({"4231": set(frost_times or {_t(1)})})
    client = _Client(frost, record, lands=lands)
    source = _Source(series if series is not None else {43002: [_obs(0), _obs(1), _obs(2), _obs(3, None)]},
                     failing, flaky)
    code = catchup.main(["--start", START, "--end", END, "--retry-pause", "0", *argv],
                        source=source, client=client, frost=frost)
    return code, client, frost


def test_missing_observations_are_the_times_frost_lacks():
    """protects=only RIVM observations whose time FROST does not hold are pushed, each time once, never a null;
    fails_when=the catch-up re-pushes hours FROST has (duplicates) or pushes nulls;
    no_claim=whether FROST's row has the same value."""
    rivm = [_obs(0), _obs(1), _obs(0), _obs(2, None), {"phenomenonTime": "2026-11-25T03:00:00Z/2026-11-25T04:00:00Z", "result": 1}]

    missing = catchup.missing_observations(rivm, {_t(1)})

    assert [o["phenomenonTime"][:13] for o in missing] == ["2026-11-25T00", "2026-11-25T03"]


@pytest.mark.parametrize("value", [
    "2026-11-25T03:00:00Z",
    "2026-11-25T03:00:00.000Z/2026-11-25T04:00:00.000Z",
    {"start": "2026-11-25T03:00:00+00:00"},
    {"start": "2026-11-25T04:00:00+01:00", "end": "2026-11-25T05:00:00+01:00"},
])
def test_phenomenon_time_in_every_shape_frost_answers(value: Any) -> None:
    """protects=FROST's phenomenonTime is read as an instant, an interval string and the v2.0 {"start": ...} object;
    fails_when=one shape fails every comparison (the first full dry run: 3,714 of 3,815 failed on the object);
    no_claim=which shape a given FROST version answers."""
    assert catchup._start_time(value) == _t(3)


class _FrostPage:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict[str, Any]:
        return self.data


def test_frost_reader_follows_pages_of_v2_objects():
    pages = iter([
        {"value": [{"phenomenonTime": {"start": "2026-11-25T00:00:00Z"}}], "@nextLink": "next"},
        {"value": [{"phenomenonTime": {"start": "2026-11-25T01:00:00Z"}}]},
    ])

    class _Requests:
        @staticmethod
        def get(url: str, **_: Any) -> _FrostPage:
            return _FrostPage(next(pages))

    frost = object.__new__(catchup.Frost)
    frost._requests, frost.base, frost.headers = _Requests(), "https://frost.example/v2.0", {}

    assert frost.times("4231", _t(0), _t(4)) == {_t(0), _t(1)}


BASE = "https://rivm.example/v1.0"


def _thing(thing_id: int, name: str) -> dict[str, Any]:
    return {"@iot.id": thing_id, "name": name,
            "Locations": [{"location": {"type": "Point", "coordinates": [4.3, 52.0]}}],
            "Datastreams": [{"@iot.id": thing_id * 10, "ObservedProperty": {"name": "pm2_5"}}]}


class _ThingsClient:
    """RIVM /Things in two pages; the second fails `fail` times before it answers."""

    def __init__(self, fail: int) -> None:
        self.fail, self.calls = fail, []

    async def get(self, path: str, params: dict | None = None) -> dict:
        self.calls.append(path)
        if path == catchup.THINGS_PATH:
            return {"value": [_thing(1, "LTD_1")], "@iot.nextLink": f"{BASE}/Things?$skip=100"}
        if self.fail:
            self.fail -= 1
            raise TimeoutError
        return {"value": [_thing(2, "LTD_2")]}


def _things_source(fail: int) -> Any:
    source = object.__new__(_Source)
    source._discovered_things, source._client = {}, _ThingsClient(fail)
    return source


def test_discovery_tries_a_failed_page_again_and_finds_every_thing():
    """protects=a RIVM Things page that times out is tried again, so every Thing is compared;
    fails_when=discovery stops at the failed page and the run covers part of the Things (2026-11-28: 1,442 of
    3,815 datastreams);
    no_claim=RIVM's paging beyond @iot.nextLink."""
    source, said = _things_source(fail=2), []

    asyncio.run(catchup.discover_all(source, base_url=BASE, pause=0, progress=said.append))

    assert sorted(source._discovered_things) == [1, 2]
    assert source._discovered_things[2]["datastreams"] == [{"ds_id": 20, "observed_property": "pm2_5"}]
    assert source._client.calls[1:] == ["/Things?$skip=100"] * 3
    assert sum("failed" in line for line in said) == 2 and "2 RIVM Things discovered (2 pages)" in said[-1]


def test_discovery_stops_the_run_when_a_page_keeps_failing():
    source = _things_source(fail=5)

    with pytest.raises(RuntimeError, match="failed 3 times"):
        asyncio.run(catchup.discover_all(source, base_url=BASE, attempts=3, pause=0, progress=lambda _m: None))


def test_targets_are_the_rivm_datastreams_the_connector_routes_to_frost():
    source = _Source({})
    mapping = {"sm-12507::pm2_5": "4231"}

    assert [(t.thing_id, t.rivm_ds, t.frost_ds) for t in
            catchup.targets_of(source._discovered_things, mapping, only_frost=None, only_things=None)] == [(12507, 43002, "4231")]
    assert catchup.targets_of(source._discovered_things, mapping, only_frost={"999"}, only_things=None) == []
    assert catchup.targets_of(source._discovered_things, mapping, only_frost=None, only_things={9205}) == []


def test_dry_run_counts_and_pushes_nothing(capsys):
    code, client, _ = _run([])

    assert code == catchup.EXIT_OK and client.pushed == [] and client.warmed
    # RIVM 00, 01, 02 and a null at 03; FROST holds 01: 00 and 02 are missing.
    assert "missing in FROST 2" in capsys.readouterr().out


def test_apply_records_first_pushes_the_connectors_readings_and_verifies(tmp_path: Path):
    """protects=--apply records each (datastream, time) before its push, pushes readings labelled as the source labels
    them, and verifies nothing is left;
    fails_when=a push goes out unrecorded, readings carry another sensor_id or property, or verification is skipped;
    no_claim=FROST's own handling of the push."""
    record = tmp_path / "record.csv"
    series = {43002: [_obs(0), _obs(1), _obs(2)]}

    code, client, frost = _run(["--apply", "--record", str(record), "--batch", "1"], series=series, record=record)

    assert code == catchup.EXIT_OK
    assert [(r.sensor_id, r.observed_property, r.timestamp) for r in client.pushed] == [
        ("sm-12507", "pm2_5", _t(0)), ("sm-12507", "pm2_5", _t(2))]
    assert client.unrecorded == []
    assert catchup.read_record(record) == [("4231", _t(0)), ("4231", _t(2))]
    assert frost.store["4231"] == {_t(0), _t(1), _t(2)}


def test_verification_fails_when_pushed_hours_are_still_missing(tmp_path: Path, capsys):
    record = tmp_path / "record.csv"

    code, _, _ = _run(["--apply", "--record", str(record)], series={43002: [_obs(0)]}, record=record, lands=False)

    assert code == catchup.EXIT_VERIFY
    assert "still missing" in capsys.readouterr().out


def test_a_failing_rivm_datastream_is_reported_and_skipped(capsys):
    code, client, _ = _run([], failing={43002})

    out = capsys.readouterr().out
    assert code == catchup.EXIT_OK and client.pushed == []
    # The side and the exception type are reported: a timeout's message is often empty.
    assert "failed comparisons 1" in out and "failed 1: RIVM RuntimeError" in out
    assert "pass 3 of 3" in out


def test_a_comparison_that_fails_once_is_compared_again(capsys):
    """protects=a RIVM timeout on the first pass does not drop the datastream: a later pass compares it;
    fails_when=failed comparisons are skipped for good (the full dry run had ~850 RIVM timeouts);
    no_claim=how long RIVM stays slow."""
    code, _, _ = _run([], flaky={43002})

    out = capsys.readouterr().out
    assert code == catchup.EXIT_OK
    assert "pass 2 of 3" in out and "pass 3 of 3" not in out
    assert "missing in FROST 2; pushed 0; failed comparisons 0" in out


def test_revert_deletes_only_with_apply(tmp_path: Path):
    """protects=--revert deletes the observations at the recorded (datastream, time) pairs, and only with --apply;
    fails_when=a dry run deletes, or other times are touched;
    no_claim=FROST's delete permissions."""
    record = tmp_path / "record.csv"
    catchup.append_record(record, [("4231", _t(0))])
    frost = _Frost({"4231": {_t(0), _t(1)}})

    assert catchup.main(["--revert", "--record", str(record)], frost=frost, client=object()) == catchup.EXIT_OK
    assert frost.deleted == []
    assert catchup.main(["--revert", "--record", str(record), "--apply"], frost=frost, client=object()) == catchup.EXIT_OK
    assert frost.deleted == ["4231@00"]


def test_a_quoted_sensorthings_value_stops_the_run_without_printing_it(monkeypatch, capsys):
    """protects=a value `docker run --env-file` left quoted stops the script before the client reads it;
    fails_when=the client splits a quoted SENSORTHINGS_BASE_URLS into bogus targets and logs their names, password
    included (the canary of 2026-11-28);
    no_claim=how the connector itself parses its settings."""
    monkeypatch.setenv("SENSORTHINGS_BASE_URLS", "'[{\"url\": \"https://frost.example\", \"auth_password\": \"s3cret\"}]'")
    monkeypatch.setenv("SENSORTHINGS_DEFAULT_PROJECT_DESCRIPTION", "plain value")

    code, client, _ = _run([])

    captured = capsys.readouterr()
    assert code == catchup.EXIT_ERROR and not client.warmed
    assert "SENSORTHINGS_BASE_URLS" in captured.err and "DEFAULT_PROJECT" not in captured.err
    assert "s3cret" not in captured.err + captured.out


@pytest.mark.parametrize("argv", [
    ["--apply"],
    ["--revert"],
    ["--start", "2026-11-27T00:00:00Z", "--end", "2026-11-26T00:00:00Z"],
])
def test_bad_arguments_are_refused(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        catchup.parse_args(argv)
