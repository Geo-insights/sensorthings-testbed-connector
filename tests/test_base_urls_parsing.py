"""SENSORTHINGS_BASE_URLS parsing: the FROST targets and URLs the connector pushes to.

On 2026-11-28 a throwaway container got SENSORTHINGS_BASE_URLS through ``docker run
--env-file``, which keeps the env file's single quotes. The JSON then failed to parse,
was split at its commas into bogus targets, and a log line printed their names, FROST
write password included.
"""

from __future__ import annotations

import logging

import pytest

from app import config

PRIMARY = "https://frost.example/FROST-Server/v1.1"
PASSWORD = "s3cret-write-pass"
TARGET_JSON = (
    '[{"url": "https://frost2.example/FROST-Server/v2.0", "label": "frost-two", '
    f'"auth_username": "write", "auth_password": "{PASSWORD}"}}]'
)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SENSORTHINGS_BASE_URL", PRIMARY)
    for name in ("SENSORTHINGS_BASE_URLS", "SENSORTHINGS_AUTH_USERNAME", "SENSORTHINGS_AUTH_PASSWORD",
                 "SENSORTHINGS_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)


def _urls() -> list[str]:
    return [t.url for t in config._load_frost_targets()]


def test_a_json_list_of_targets_is_read_with_its_own_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SENSORTHINGS_BASE_URLS", TARGET_JSON)

    targets = config._load_frost_targets()

    assert [t.url for t in targets] == [PRIMARY, "https://frost2.example/FROST-Server/v2.0"]
    assert (targets[1].label, targets[1].auth_username, targets[1].auth_password) == ("frost-two", "write", PASSWORD)
    assert config._load_base_urls() == (PRIMARY, "https://frost2.example/FROST-Server/v2.0")


@pytest.mark.parametrize("quoted", [f"'{TARGET_JSON}'", f'"{TARGET_JSON}"', TARGET_JSON[:-2]])
def test_json_that_does_not_parse_is_refused_without_logging_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, quoted: str
) -> None:
    """protects=a JSON-looking SENSORTHINGS_BASE_URLS that does not parse (an env file's quotes kept, or cut off)
    adds no target, and the error names the variable but never prints the value;
    fails_when=the value is split at its commas into bogus targets whose URLs and labels carry JSON fragments,
    auth_password included (they get logged on every push);
    no_claim=what docker or compose do with quotes."""
    monkeypatch.setenv("SENSORTHINGS_BASE_URLS", quoted)

    with caplog.at_level(logging.ERROR, logger="app.config"):
        targets = config._load_frost_targets()
        base_urls = config._load_base_urls()

    assert [t.url for t in targets] == [PRIMARY] and base_urls == (PRIMARY,)
    assert all(PASSWORD not in f"{t.url} {t.label}" for t in targets)
    assert "SENSORTHINGS_BASE_URLS" in caplog.text and PASSWORD not in caplog.text


@pytest.mark.parametrize(("value", "extra"), [
    ("https://a.example/v1.1, https://b.example/v1.1/", ["https://a.example/v1.1", "https://b.example/v1.1"]),
    ('"https://a.example/v1.1,https://b.example/v1.1"', ["https://a.example/v1.1", "https://b.example/v1.1"]),
    ('{"url": "https://a.example/v1.1", "label": "a"}', ["https://a.example/v1.1"]),
    ('["https://a.example/v1.1"]', ["https://a.example/v1.1"]),
])
def test_plain_urls_a_json_string_and_one_json_object_are_read(
    monkeypatch: pytest.MonkeyPatch, value: str, extra: list[str]
) -> None:
    monkeypatch.setenv("SENSORTHINGS_BASE_URLS", value)

    assert _urls() == [PRIMARY, *extra]
    assert list(config._load_base_urls()) == [PRIMARY, *extra]


def test_json_of_another_type_is_refused(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("SENSORTHINGS_BASE_URLS", "42")

    with caplog.at_level(logging.ERROR, logger="app.config"):
        assert _urls() == [PRIMARY]
    assert "SENSORTHINGS_BASE_URLS" in caplog.text


def test_no_extra_targets_without_the_variable() -> None:
    assert _urls() == [PRIMARY] and config._load_base_urls() == (PRIMARY,)
