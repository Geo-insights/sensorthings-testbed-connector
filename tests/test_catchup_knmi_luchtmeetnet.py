"""scripts/catchup_knmi_luchtmeetnet.py: which readings it pushes, the record, verification and partial answers.

Fakes stand in for the two APIs, the connector's client and the FROST reader; the sources' own parsers run. No network.
"""

from __future__ import annotations

import csv
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from scripts import catchup_knmi_luchtmeetnet as catchup

START, END = "2026-12-12T01:00:00Z", "2026-12-12T01:30:00Z"
T0 = datetime(2026, 12, 12, 1, tzinfo=UTC)
TEN = timedelta(minutes=10)
STATION = "0-20000-0-06260"
FAST = ["--retry-pause", "0", "--request-pause", "0", "--attempts", "2"]


class _Map:
    def __init__(self, mapping: dict[str, str]) -> None:
        self.mapping = mapping

    def snapshot(self) -> dict[str, str]:
        return dict(self.mapping)


class _Frost:
    def __init__(self, times: dict[str, set[datetime]]) -> None:
        self.store = times

    def times(self, ds: str, start: datetime, end: datetime) -> set[datetime]:
        return {t for t in self.store.get(ds, set()) if start <= t < end}


class _Client:
    """The connector's client; push_observations writes into the fake FROST and checks the record came first."""

    def __init__(self, mapping: dict[str, str], frost: _Frost, record: Path | None = None, *, lands: bool = True) -> None:
        self._datastream_ids, self.frost, self.record, self.lands = _Map(mapping), frost, record, lands
        self.pushed: list[Any] = []
        self.sources: set[str] = set()

    def warm_datastream_cache(self) -> int:
        return 1

    def push_observations(self, readings: list[Any], *, source: str) -> dict[str, Any]:
        assert self.record is not None
        recorded = {r["phenomenon_time"] for r in csv.DictReader(self.record.open(encoding="utf-8"))}
        assert all(catchup._iso(r.timestamp) in recorded for r in readings)
        self.sources.add(source)
        self.pushed += readings
        if self.lands:
            for r in readings:
                ds = self._datastream_ids.mapping[f"{r.sensor_id}::{r.observed_property}"]
                self.frost.store.setdefault(ds, set()).add(r.timestamp)
        return {"total_sent": len(readings)}


def _knmi_answer(when: datetime, station: str = STATION) -> dict[str, Any]:
    return {"coverages": [{
        "eumetnet:locationId": station,
        "domain": {"axes": {"x": {"values": [5.18]}, "y": {"values": [52.1]}, "t": {"values": [catchup._iso(when)]}}},
        "ranges": {"ta": {"values": [4.5]}, "pp": {"values": [1012.0]}},
    }]}


KNMI_MAP = {f"knmi-{STATION}::temperature": "10", "luchtmeetnet-NL1::pm10": "20"}


def _knmi(argv: list[str], *, get: Any = _knmi_answer, held: set[datetime] | None = None,
          record: Path | None = None, lands: bool = True) -> tuple[int, _Client]:
    frost = _Frost({"10": set(held or ())})
    client = _Client(KNMI_MAP, frost, record, lands=lands)

    def fetch(args: Any, ids: set[str]) -> Any:
        return catchup.fetch_knmi(args, ids, get=get)

    code = catchup.main(["knmi", "--start", START, "--end", END, *FAST, *argv], client=client, frost=frost, fetch=fetch)
    return code, client


def test_slots_cover_the_window_end_exclusive():
    """protects=every 10-minute slot of the window once, the end not; fails_when=a slot is skipped or the end is
    taken too; no_claim=which slots KNMI has."""
    assert list(catchup.slots(T0, T0 + 3 * TEN)) == [T0, T0 + TEN, T0 + 2 * TEN]
    assert next(catchup.slots(T0 + timedelta(minutes=1), T0 + 3 * TEN)) == T0 + TEN


def test_knmi_pushes_only_what_frost_lacks(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """protects=each slot FROST lacks is recorded, then pushed once with the connector's labels; a property without
    a datastream is counted, not pushed; fails_when=a held time is pushed again or the record comes after;
    no_claim=KNMI's real answer format."""
    record = tmp_path / "r.csv"
    code, client = _knmi(["--apply", "--record", str(record)], held={T0 + TEN}, record=record)

    assert code == catchup.EXIT_OK
    assert [(r.timestamp, r.observed_property, r.value) for r in client.pushed] == [
        (T0, "temperature", 4.5), (T0 + 2 * TEN, "temperature", 4.5)]
    assert client.pushed[0].sensor_id == f"knmi-{STATION}" and client.pushed[0].thing_name == "KNMI KNMI-52.10-5.18"
    assert client.sources == {"knmi_weather"}
    out = capsys.readouterr().out
    assert "3 without a datastream {'air_pressure': 3}" in out and "nothing missing any more; pushed 2" in out


def test_dry_run_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """protects=the default only reads; fails_when=a run without --apply pushes; no_claim=the API's load."""
    code, client = _knmi([])
    assert code == catchup.EXIT_OK and client.pushed == []
    assert "3 missing in FROST in 1 datastreams" in capsys.readouterr().out


def test_knmi_answer_for_another_time_is_not_used(capsys: pytest.CaptureFixture[str]):
    """protects=a slot's readings carry that slot's time; fails_when=an API answering with its newest value fills
    the hole with one repeated reading; no_claim=why the API would."""
    code, _ = _knmi([], get=lambda _when: _knmi_answer(T0 + 99 * TEN))
    assert code == catchup.EXIT_OK and "0 readings from the source" in capsys.readouterr().out


def test_failed_slot_is_retried_then_reported(capsys: pytest.CaptureFixture[str]):
    """protects=a slot that fails once is asked again, one that keeps failing makes the run partial (exit 1);
    fails_when=a hole is left silently; no_claim=the pause between tries."""
    calls: dict[datetime, int] = {}

    def get(when: datetime) -> Any:
        calls[when] = calls.get(when, 0) + 1
        if when == T0 + TEN or (when == T0 and calls[when] == 1):
            raise TimeoutError
        return _knmi_answer(when)

    code, _ = _knmi([], get=get)
    out = capsys.readouterr().out
    assert code == catchup.EXIT_ERROR and calls == {T0: 2, T0 + TEN: 2, T0 + 2 * TEN: 1}
    assert "2 missing in FROST" in out and "KNMI 2026-12-12T01:10:00Z: TimeoutError" in out


def test_verification_reports_pushes_that_did_not_land(tmp_path: Path):
    """protects=exit 4 when FROST still lacks pushed readings; fails_when=a lost push reads as done."""
    record = tmp_path / "r.csv"
    code, _ = _knmi(["--apply", "--record", str(record)], record=record, lands=False)
    assert code == catchup.EXIT_VERIFY


def test_stations_limits_the_run(capsys: pytest.CaptureFixture[str]):
    """protects=--stations is a canary; fails_when=it is ignored, or an unknown station compares nothing silently."""
    assert _knmi(["--stations", STATION])[0] == catchup.EXIT_OK
    assert _knmi(["--stations", "0-20000-0-99999"])[0] == catchup.EXIT_ERROR


def _lm_row(hour: int, formula: str = "PM10", value: float = 12.0) -> dict[str, Any]:
    return {"formula": formula, "value": value, "timestamp_measured": f"2026-12-12T{hour:02d}:00:00+00:00"}


def test_luchtmeetnet_reads_every_page_inside_the_window(capsys: pytest.CaptureFixture[str]):
    """protects=all pages of a station are read, rows outside [start, end) or without a time dropped, and the
    readings named after the station list; fails_when=only page 1 is read, or an undated row gets the current time;
    no_claim=the API's page size."""
    asked: list[tuple[str, dict[str, str]]] = []
    rows = {"1": [_lm_row(1), {"formula": "PM10", "value": 1.0}], "2": [_lm_row(2), _lm_row(3)]}

    def get(path: str, params: dict[str, str]) -> Any:
        asked.append((path, params))
        if path == "/stations":
            return {"pagination": {"last_page": 1}, "data": [{"number": "NL1", "location": "Delft"}]}
        return {"pagination": {"last_page": 2}, "data": rows[params["page"]]}

    args = catchup.parse_args(["luchtmeetnet", "--start", START, "--end", "2026-12-12T03:00:00Z", *FAST])
    got = catchup.fetch_luchtmeetnet(args, {"luchtmeetnet-NL1", "luchtmeetnet-NL2"}, get=get)

    assert [(r.sensor_id, r.thing_name, r.timestamp.hour) for r in got.readings] == [
        ("luchtmeetnet-NL1", "Luchtmeetnet Delft", 1), ("luchtmeetnet-NL1", "Luchtmeetnet Delft", 2)]
    assert got.failed == ["Luchtmeetnet NL2: not in the station list"]
    assert [p["page"] for path, p in asked if path == "/measurements"] == ["1", "2"]


@pytest.mark.parametrize("argv", [
    ["knmi", "--start", START, "--end", "2099-01-01T00:00:00Z"],
    ["knmi", "--start", END, "--end", START],
    ["knmi", "--start", START, "--end", END, "--apply"],
])
def test_refuses_unsafe_arguments(argv: list[str]):
    """protects=no window in the future, none reversed, and no push without a record; fails_when=it starts."""
    with pytest.raises(SystemExit) as exc:
        catchup.parse_args(argv)
    assert exc.value.code == 2
