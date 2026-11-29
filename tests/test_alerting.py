"""The alert cooldown covers the validation incidents log, not only the webhook.

While a Kafka topic is quiet, the stall watchdog calls send_alert every poll.
The cooldown (ALERT_MIN_INTERVAL_SECONDS) used to gate only the webhook, so each
call still wrote an incident: 96 critical alert.kafka.stall incidents in two
hours on 2026-11-27, with no webhook configured at all.
"""

from __future__ import annotations

import dataclasses
import types
from typing import Any

import pytest

import app.services.alerting as alerting
from app.services import validation


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def setup(monkeypatch) -> tuple[_Clock, list[dict[str, Any]], list[dict[str, Any]]]:
    clock = _Clock()
    incidents: list[dict[str, Any]] = []
    posts: list[dict[str, Any]] = []
    monkeypatch.setattr(alerting, "time", types.SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(alerting, "_last_sent", {})
    monkeypatch.setattr(
        alerting, "settings",
        dataclasses.replace(alerting.settings, alert_min_interval_seconds=1800, alert_webhook_url="",
                            alert_webhook_secret=""),
    )
    monkeypatch.setattr(validation.recorder, "record_incident", lambda **kw: incidents.append(kw))
    monkeypatch.setattr(alerting.requests, "post", lambda url, **kw: posts.append({"url": url, **kw})
                        or types.SimpleNamespace(status_code=200))
    return clock, incidents, posts


def _stall() -> bool:
    return alerting.send_alert("kafka.stall", "No Kafka observations", level="critical", dedup_key="kafka.stall")


def test_a_persistent_condition_writes_one_incident_per_cooldown(setup):
    """protects=a quiet topic gives one stall incident when it starts and a reminder per cooldown, not one per poll;
    fails_when=every watchdog call writes an incident (2026-11-27: 96 in two hours);
    no_claim=what the watchdog decides is a stall."""
    clock, incidents, _ = setup

    _stall()
    for _ in range(50):  # the watchdog's polls, 35 s apart
        clock.now += 35
        _stall()
    assert [i["kind"] for i in incidents] == ["alert.kafka.stall"]

    clock.now += 1800  # past the cooldown since the first alert
    _stall()
    assert len(incidents) == 2


def test_force_and_other_keys_are_not_held_back(setup):
    """protects=recovery notices (force) and alerts of another key still reach the incidents log during a cooldown;
    fails_when=one key's cooldown hides every alert;
    no_claim=the webhook payload."""
    _clock, incidents, _ = setup

    _stall()
    _stall()
    alerting.send_alert("dlq.backlog", "Dead-letter queue drained", level="info", dedup_key="dlq.backlog", force=True)
    alerting.send_alert("kafka.auth_failure", "auth failed", level="critical")

    assert [i["kind"] for i in incidents] == ["alert.kafka.stall", "alert.dlq.backlog", "alert.kafka.auth_failure"]


def test_the_webhook_gets_what_the_incidents_log_gets(setup, monkeypatch):
    """protects=with a webhook configured, the first alert is recorded and posted once, repeats inside the cooldown
    neither; fails_when=the incidents log and the webhook disagree about which alerts went out;
    no_claim=the HTTP status the webhook answers."""
    _clock, incidents, posts = setup
    monkeypatch.setattr(alerting, "settings", dataclasses.replace(alerting.settings, alert_webhook_url="https://hook.example"))

    assert _stall() is True
    assert _stall() is False

    assert len(incidents) == 1 and len(posts) == 1
    assert posts[0]["url"] == "https://hook.example"
