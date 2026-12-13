"""What is stored in FROST: one Sensor.Community reading per interval, and no repeated labels.

FROST's disk filled on 2026-12-12. Sensor.Community sent 95% of the rows, about one per
2.5 minutes and datastream, and labels nobody read from a stored row took a quarter of it.
"""

from __future__ import annotations

import asyncio
import copy
import json
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import app.main as main
from app.config import Settings, settings
from app.models import SensorReading
from app.services import sensor_community_source as sc_module
from app.services import sensorthings_client as stc
from app.services.sensor_community_source import SensorCommunityPollingSource
from app.services.sensorthings_client import LABELS_NOT_STORED, SensorThingsClient, _stored_payload
from app.sta.canonical import CanonicalDatastream
from tests.test_sensorthings_client_routing import BASE_URL, _settings

T0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)  # the start of a five-minute window


def _r(seconds: float, value: float = 1.0, loc: str = "5", prop: str = "pm10", sensor_id: str | None = None) -> SensorReading:
    return SensorReading(
        sensor_id=sensor_id or f"sensor_community-{loc}", sensor_name=f"SensorCommunity {loc} SDS011 sensor",
        observed_property=prop, observed_property_name=prop, unit="ug/m3", value=value,
        timestamp=T0 + timedelta(seconds=seconds), location=loc, thing_name=f"SensorCommunity {loc}", quality="good",
    )


def _every(seconds: int):
    return lambda reading: seconds


def _offsets(readings: list[SensorReading]) -> list[float]:
    return [(r.timestamp - T0).total_seconds() for r in readings]


# ---------------------------------------------------------------------------
# One reading per interval
# ---------------------------------------------------------------------------


def test_the_first_reading_of_each_window_is_kept_whatever_the_order():
    readings = [_r(460), _r(310), _r(299), _r(150), _r(10)]  # newest first, as Sensor.Community lists them

    assert _offsets(main._first_per_interval(readings, {}, _every(300))) == [310, 10]


def test_a_window_that_has_a_stored_reading_gets_no_second_one():
    """Two polls in one window, and a restart inside it: the mark (seeded from FROST) is that reading."""
    marks = {"sensor_community-5::pm10": T0 + timedelta(seconds=10)}

    assert _offsets(main._first_per_interval([_r(299), _r(150)], marks, _every(300))) == []
    assert _offsets(main._first_per_interval([_r(301), _r(299)], marks, _every(300))) == [301]
    marks = {"sensor_community-5::pm10": T0 + timedelta(seconds=310)}
    assert _offsets(main._first_per_interval([_r(10)], marks, _every(300))) == []


def test_sensors_and_properties_have_windows_of_their_own():
    readings = [_r(10), _r(11, prop="pm2_5"), _r(12, loc="6"), _r(13, sensor_id="sensor_community-5-sds011")]

    assert main._first_per_interval(readings, {}, _every(300)) == readings


def test_two_values_at_one_time_give_one_stored_reading_the_first_listed():
    assert [r.value for r in main._first_per_interval([_r(10, 1.0), _r(10, 2.0)], {}, _every(300))] == [1.0]


def test_an_interval_of_zero_keeps_every_reading_in_its_place():
    noise = [_r(20, prop="noise_laeq"), _r(140, prop="noise_laeq")]
    readings = [noise[1], _r(200), _r(100), noise[0]]

    kept = main._first_per_interval(readings, {}, lambda r: 0 if r.observed_property == "noise_laeq" else 300)

    assert kept == [noise[1], readings[2], noise[0]]


def test_a_sensor_reporting_every_150_seconds_keeps_one_reading_in_every_window():
    """Over a day of five-minute polls that each look back five minutes, with the loop's own steps."""
    marks: dict[str, datetime] = {}
    stored: list[SensorReading] = []
    for poll in range(300, 86_400 + 1, 300):
        window = [_r(t) for t in range(0, 86_400, 150) if poll - 300 <= t <= poll]
        new = main._first_per_interval(main._dedup_readings(window[::-1], marks), marks, _every(300))
        main._update_timestamps(new, marks)
        stored += new

    assert sorted(_offsets(stored)) == [300 * i for i in range(288)]


# ---------------------------------------------------------------------------
# Which readings Sensor.Community stores in full
# ---------------------------------------------------------------------------


@pytest.fixture()
def source(monkeypatch, tmp_path):
    values = {**vars(settings), "sensor_community_min_interval_seconds": 300,
              "sensor_community_full_rate_locations": frozenset({"75367"}),
              "sensor_community_owners_path": str(tmp_path / "owners.json")}
    monkeypatch.setattr(sc_module, "settings", types.SimpleNamespace(**values))
    return SensorCommunityPollingSource()


def test_noise_and_linked_stations_are_stored_in_full(source):
    assert source.storage_interval(_r(0)) == 300
    assert source.storage_interval(_r(0, loc="75367")) == 0
    assert source.storage_interval(_r(0, loc="7536")) == 300
    for prop in sc_module.NOISE_PROPERTIES:
        assert source.storage_interval(_r(0, prop=prop)) == 0


@pytest.mark.parametrize("seconds", [0, 600])
def test_the_interval_is_the_configured_one(source, monkeypatch, seconds):
    monkeypatch.setattr(sc_module.settings, "sensor_community_min_interval_seconds", seconds)

    assert source.storage_interval(_r(0)) == seconds


def test_the_noise_properties_are_the_canonical_ones():
    assert {m.value for m in CanonicalDatastream if m.value.startswith("noise_l")} == sc_module.NOISE_PROPERTIES


def test_other_sources_store_everything():
    from app.services.ohnics_source import OhnicsPollingSource

    assert OhnicsPollingSource().storage_interval(_r(0)) == 0


def test_the_defaults_are_safe_for_a_new_installation():
    fields = Settings.__dataclass_fields__
    assert fields["sensor_community_min_interval_seconds"].default == 300
    assert fields["sensor_community_full_rate_locations"].default == frozenset()
    assert fields["frost_store_all_labels"].default is False


# ---------------------------------------------------------------------------
# The polling loop applies it
# ---------------------------------------------------------------------------


class _Stop(BaseException):
    pass


class _ScriptedSource:
    source_name = "lean_test_source"

    def __init__(self, cycles: list[list[SensorReading]]) -> None:
        self._cycles = list(cycles)

    def poll_interval(self) -> int:
        return 300

    def entity_sets(self) -> list[dict[str, Any]]:
        return []

    def storage_interval(self, reading: SensorReading) -> int:
        return 0 if reading.observed_property == "noise_laeq" else 300

    async def fetch_readings(self) -> list[SensorReading]:
        if not self._cycles:
            raise _Stop
        return self._cycles.pop(0)


def _run_loop(monkeypatch, cycles, results=None) -> list[list[float]]:
    pushed: list[list[float]] = []
    answers = list(results or [])

    def push(readings, *, source):
        pushed.append(_offsets(readings))
        return answers.pop(0) if answers else {"total_sent": len(readings)}

    async def no_sleep(seconds):
        return None

    monkeypatch.setattr(main.client, "push_observations", push)
    monkeypatch.setattr(main, "_seed_timestamps_from_frost", lambda name: {"sensor_community-5::pm10": T0 - timedelta(seconds=400)})
    monkeypatch.setattr(main, "asyncio", types.SimpleNamespace(sleep=no_sleep))
    with pytest.raises(_Stop):
        asyncio.run(main._polling_ingest_loop(_ScriptedSource(cycles)))
    return pushed


def test_the_loop_pushes_one_reading_per_window(monkeypatch):
    cycles = [[_r(280), _r(130), _r(5)], [_r(430), _r(280)], [_r(590), _r(430)], [_r(740), _r(590)]]

    assert _run_loop(monkeypatch, cycles) == [[5], [430], [740]]


def test_readings_stored_in_full_are_still_pushed_once(monkeypatch):
    """Two polls overlap; a reading without an interval has only the duplicate check to stop it."""
    cycles = [[_r(130, prop="noise_laeq"), _r(5, prop="noise_laeq")], [_r(280, prop="noise_laeq"), _r(130, prop="noise_laeq")]]

    assert _run_loop(monkeypatch, cycles) == [[130, 5], [280]]


def test_the_log_tells_how_many_readings_were_not_stored(monkeypatch, caplog):
    with caplog.at_level("INFO", logger=main.logger.name):
        _run_loop(monkeypatch, [[_r(280), _r(130), _r(5)]])

    assert "new=1 pushed=1 not_stored=2" in caplog.text


def test_a_reading_that_found_no_datastream_leaves_its_window_open(monkeypatch):
    unresolved = {"total_sent": 0, "results": [{
        "sensor_id": "sensor_community-5", "observed_property": "pm10", "ok": False, "unresolved": True}]}

    assert _run_loop(monkeypatch, [[_r(5)], [_r(130), _r(5)]], [unresolved]) == [[5], [5]]


# ---------------------------------------------------------------------------
# Labels
# ---------------------------------------------------------------------------

KEPT = {"sensor_id", "sensor_name", "observed_property", "thing_name"}


class _Answer:
    ok = True
    status_code = 201
    text = "[]"

    def __init__(self, body: Any = None) -> None:
        self._body = body if body is not None else []
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        return self._body


def _client(monkeypatch, tmp_path: Path, **overrides: Any) -> SensorThingsClient:
    cache = tmp_path / "registered_entities.json"
    cache.write_text(json.dumps({"datastreams": {"sensor_community-5::pm10": "7", "tgv-1::pm10": "8"}}), encoding="utf-8")
    monkeypatch.setattr(stc, "settings", _settings(tmp_path, **overrides))
    stc.observation_breaker.record_success(BASE_URL)
    return SensorThingsClient()


def test_a_batch_carries_only_the_labels_that_are_read(monkeypatch, tmp_path):
    bodies: list[Any] = []
    monkeypatch.setattr(stc.requests, "post", lambda url, json=None, **kw: bodies.append(json) or _Answer(["http://x/1"]))
    client = _client(monkeypatch, tmp_path, frost_batch_push_enabled=True)

    result = client.push_observations([_r(0, 12.5)], source="sensor_community")

    (group,) = bodies[0]
    assert group["components"] == ["phenomenonTime", "result", "resultQuality", "parameters"]
    (row,) = group["dataArray"]
    assert row[:2] == ["2026-12-13T12:00:00Z", 12.5]
    assert set(row[3]) == KEPT
    assert result["sent"] == 1


def test_single_posts_are_lean_and_the_caller_keeps_the_full_payload(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(client._http, "post_with_retry", lambda ep, pl, ds: sent.append(pl) or _Answer())
    for stack in client._target_stacks:
        monkeypatch.setattr(stack.http, "post_with_retry", lambda ep, pl, ds: sent.append(pl) or _Answer())

    client.push_observations([_r(0)], source="sensor_community")

    assert [set(pl["parameters"]) for pl in sent] == [KEPT]


def test_a_dead_letter_line_keeps_every_label_and_its_replay_is_lean(monkeypatch, tmp_path):
    """A replay routes a line by its labels, stream_key and device_eui among them."""
    client = _client(monkeypatch, tmp_path, frost_batch_push_enabled=True, frost_replay_dedup_probe=False,
                     failed_dlq_max_age_hours=48)

    def down(*args: Any, **kwargs: Any) -> Any:
        raise stc.requests.ConnectionError("FROST unreachable")

    monkeypatch.setattr(stc.requests, "post", down)
    client.push_observations([_r(0)], source="sensor_community")
    (line,) = (tmp_path / "failed_observations.jsonl").read_text(encoding="utf-8").splitlines()
    assert set(json.loads(line)["payload"]["parameters"]) == KEPT | LABELS_NOT_STORED

    posted: list[Any] = []
    monkeypatch.setattr(stc.requests, "post", lambda url, json=None, **kw: posted.append(json) or _Answer())
    stc.observation_breaker.record_success(BASE_URL)
    assert client.replay_failed_observations()["replayed"] == 1
    assert set(posted[0]["parameters"]) == KEPT


@pytest.mark.parametrize("field_name", ["parameters", "properties"])
def test_stored_payload_is_a_copy_for_both_versions(monkeypatch, tmp_path, field_name):
    monkeypatch.setattr(stc, "settings", _settings(tmp_path))
    label = {"sensor_id": "s", "observed_property": "pm10", "sensor_name": "n", "thing_name": "t",
             "unit": "u", "location": "l", "device_eui": None, "stream_key": None}
    payload = {"result": 1, field_name: label}
    before = copy.deepcopy(payload)

    assert set(_stored_payload(payload)[field_name]) == KEPT
    assert payload == before


def test_tgv_rows_unlabelled_rows_and_the_switch_keep_what_they_have(monkeypatch, tmp_path):
    label = {"sensor_id": "tgv-1", "observed_property": "co2", "location": "tgv", "unit": "ppm"}
    monkeypatch.setattr(stc, "settings", _settings(tmp_path))
    for payload in ({"parameters": label}, {"result": 1}, {"parameters": {"diagnostic": True, "unit": "x"}}):
        assert _stored_payload(payload) is payload
    monkeypatch.setattr(stc, "settings", _settings(tmp_path, frost_store_all_labels=True))
    payload = {"parameters": {**label, "sensor_id": "knmi-1"}}
    assert _stored_payload(payload) is payload
