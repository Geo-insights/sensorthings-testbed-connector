import asyncio
import logging
import threading
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing, asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.frost.odata_fields import FrostODataFields, odata_fields_for
from app.logging_config import setup_logging
from app.routes.connector import router as connector_router
from app.routes.health import router as health_router
from app.services.sensorthings_client import client
from app.sta.canonical import resolve as resolve_canonical

setup_logging(debug=settings.debug)
logger = logging.getLogger("connector.events")

# Set by POST /connector/kafka-skip-to-latest. The persistent Kafka consumer
# checks this at the top of each cycle: when set, it seeks all partitions to
# their high watermark and commits, dropping the backlog and going live.
_kafka_skip_to_latest = threading.Event()


def _consume_and_push_once(consumer, max_messages: int = 500, timeout: float = 5.0) -> dict:
    """Consume one batch from an already-connected persistent consumer, push to
    FROST, and commit. Blocking; call via run_in_threadpool."""
    from app.pipeline.kafka_tgv import tgv_primary
    from app.sources.tgv_kafka_mapping import avro_batch_to_sensor_readings

    records = consumer.consume_batch(max_messages=max_messages, timeout=timeout)
    if not records:
        return {"pulled": 0}
    # Registers the TGV entity sets on the primary FROST target first, and raises (batch not committed) while
    # any reading belongs to a set that is not registered yet.
    readings = tgv_primary.prepare_push(avro_batch_to_sensor_readings(records))
    if settings.frost_async_push_enabled:
        # Decoupled path: hand the readings to the background FROST worker and
        # return immediately so the consume loop can pull the next batch. Kafka
        # stays live regardless of how slow the SensorThings push is. Committing
        # after the hand-off is at-least-once: FROST failures are dead-lettered
        # by push_observations (DLQ + replay). Backpressure: if the worker queue
        # is full we push inline instead of dropping.
        from app.services.frost_worker import frost_worker

        queued = frost_worker.enqueue(readings, settings.frost_worker_enqueue_timeout_seconds)
        if not queued:
            frost_worker.record_inline_fallback()
            client.push_observations(readings, source="kafka")
        pushed: int | str = "queued" if queued else "inline"
    else:
        # Legacy coupled path: push inline before commit.
        result = client.push_observations(readings, source="kafka")
        pushed = result.get("total_sent", 0)
    # Commit only after the push has been handed off (async) or completed
    # (inline) — failed observations are safely in the DLQ, so re-consuming them
    # would just create duplicates.
    consumer.commit()
    # How far behind real time is the newest observation we just handled? A large
    # value means we're replaying a stale backlog (e.g. after a long stall), so
    # downstream consumers see an old "latest" timestamp.
    newest = max((r.timestamp for r in readings if r.timestamp is not None), default=None)
    lag_seconds = (datetime.now(UTC) - newest).total_seconds() if newest is not None else None
    return {
        "pulled": len(records),
        "mapped": len(readings),
        "pushed": pushed,
        "lag_seconds": lag_seconds,
    }


def _kafka_stale_threshold(poll_seconds: int) -> int:
    """Seconds of no Kafka data after which the source is considered stalled."""
    if settings.kafka_stale_seconds > 0:
        return settings.kafka_stale_seconds
    return poll_seconds + max(0, settings.freshness_grace_seconds)


async def _kafka_ingest_loop():
    """Background loop with a single persistent Kafka consumer.

    One long-lived consumer stays subscribed across cycles and is polled
    frequently (well within ``max.poll.interval.ms``) to keep group membership
    stable. This removes the per-cycle join/rebalance churn of the old
    create/subscribe/close-every-300s design — that pattern could exceed the
    max poll interval, get the consumer evicted from the group, and drop data.

    Self-healing: on any cycle error the consumer is torn down and rebuilt on
    the next iteration (auto-reconnect, with capped backoff). A stall watchdog
    fires a critical alert and forces a reconnect when no data arrives past the
    stale threshold, and a distinct alert fires on Kafka auth/authorization
    failures so a rotated Confluent key surfaces immediately instead of as a
    silent multi-day flatline.
    """
    from app.services.alerting import send_alert
    from app.services.health_monitor import health_monitor
    from app.services.kafka_tgv_consumer import KafkaTGVConsumer

    # Poll frequently regardless of the configured cycle interval so the
    # consumer keeps sending heartbeats and stays in the group.
    poll_seconds = max(5, min(30, int(settings.kafka_tgv_poll_seconds)))
    stale_threshold = _kafka_stale_threshold(max(10, int(settings.kafka_tgv_poll_seconds)))
    # Cycle timeout: hard cap on a single consume+push cycle to prevent
    # exceeding max.poll.interval.ms when a FROST target is slow/stuck.
    cycle_timeout = max(120, settings.kafka_tgv_max_poll_interval_ms // 1000 - 120)
    logger.info(
        "Kafka ingest loop started (persistent consumer, poll every %ds, stall threshold %ds, cycle timeout %ds)",
        poll_seconds, stale_threshold, cycle_timeout,
    )

    def _drop_consumer(c) -> None:
        with suppress(Exception):
            c.close()

    consumer = None
    consecutive_failures = 0
    last_reconnect_at = 0.0

    while True:
        try:
            if consumer is None:
                consumer = KafkaTGVConsumer()
                await run_in_threadpool(consumer.connect)
                last_reconnect_at = time.monotonic()
                logger.info("Kafka persistent consumer connected")
            # One-shot skip-to-latest: drop the backlog and go live from the
            # topic head. Requested via POST /connector/kafka-skip-to-latest.
            if _kafka_skip_to_latest.is_set():
                advanced = await run_in_threadpool(consumer.seek_to_end_and_commit)
                _kafka_skip_to_latest.clear()
                logger.warning("Kafka skip-to-latest: advanced %d partition(s) to head", advanced)
                send_alert(
                    "kafka.skip_to_latest",
                    f"Skipped Kafka group to latest on {advanced} partition(s); backlog dropped, now live.",
                    level="info",
                    context={"partitions": advanced, "group": settings.kafka_tgv_consumer_group},
                    force=True,
                )
            try:
                summary = await asyncio.wait_for(
                    run_in_threadpool(
                        _consume_and_push_once, consumer, settings.kafka_tgv_batch_max_messages
                    ),
                    timeout=cycle_timeout,
                )
            except TimeoutError:
                logger.error(
                    "Kafka consume+push cycle exceeded %ds timeout — forcing reconnect",
                    cycle_timeout,
                )
                send_alert(
                    "kafka.cycle_timeout",
                    f"Kafka consume+push cycle exceeded {cycle_timeout}s — likely a stuck FROST target. "
                    "Reconnecting consumer to avoid max.poll.interval eviction.",
                    level="critical",
                    context={"timeout_seconds": cycle_timeout},
                    dedup_key="kafka.cycle_timeout",
                )
                if consumer is not None:
                    await run_in_threadpool(_drop_consumer, consumer)
                    consumer = None
                await asyncio.sleep(poll_seconds)
                continue
            consecutive_failures = 0
            if summary.get("pulled", 0) > 0:
                health_monitor.record_source_success("kafka")
                lag_seconds = summary.get("lag_seconds")
                logger.info(
                    "Kafka push: pulled=%s mapped=%s pushed=%s lag=%ss",
                    summary.get("pulled"), summary.get("mapped"), summary.get("pushed"),
                    int(lag_seconds) if lag_seconds is not None else "?",
                )
                # Backlog-staleness guard: if the newest observation we just
                # pushed is far behind real time, we're replaying a stale
                # backlog (downstream sees an old "latest"). Optionally auto-skip
                # to the topic head to go live; otherwise alert a human.
                if (
                    lag_seconds is not None
                    and settings.kafka_max_lag_seconds > 0
                    and lag_seconds > settings.kafka_max_lag_seconds
                    and not _kafka_skip_to_latest.is_set()
                ):
                    lag_ctx = {
                        "lag_seconds": int(lag_seconds),
                        "threshold_seconds": settings.kafka_max_lag_seconds,
                    }
                    if settings.kafka_auto_skip_on_lag:
                        _kafka_skip_to_latest.set()
                        send_alert(
                            "kafka.lag",
                            f"Kafka observation lag {int(lag_seconds)}s exceeds "
                            f"{settings.kafka_max_lag_seconds}s \u2014 auto-skipping backlog to go live.",
                            level="warning",
                            context=lag_ctx,
                            dedup_key="kafka.lag",
                        )
                    else:
                        send_alert(
                            "kafka.lag",
                            f"Kafka observation lag {int(lag_seconds)}s exceeds "
                            f"{settings.kafka_max_lag_seconds}s \u2014 replaying stale backlog. "
                            "Consider POST /connector/kafka-skip-to-latest.",
                            level="warning",
                            context=lag_ctx,
                            dedup_key="kafka.lag",
                        )
        except Exception as exc:
            consecutive_failures += 1
            logger.exception("Kafka ingest cycle failed (failure #%d)", consecutive_failures)
            health_monitor.record_source_error("kafka", f"{type(exc).__name__}: {exc}")
            if _is_kafka_auth_error(exc):
                send_alert(
                    "kafka.auth_failure",
                    "Kafka authentication/authorization failed — check the Confluent "
                    "API key/secret (likely rotated or revoked).",
                    level="critical",
                    context={"error": f"{type(exc).__name__}: {exc}", "group": settings.kafka_tgv_consumer_group},
                    dedup_key="kafka.auth_failure",
                )
            # Auto-reconnect: tear down; the next iteration rebuilds the consumer.
            if consumer is not None:
                await run_in_threadpool(_drop_consumer, consumer)
                consumer = None
            # Capped backoff that grows with consecutive failures.
            await asyncio.sleep(min(60, poll_seconds * consecutive_failures))
            continue

        # Stall watchdog — fires when cycles "succeed" but return 0 records, AND
        # (critically) when the consumer has connected but never delivered a
        # single message since the last (re)connect. In that case
        # ``source_age_seconds`` is None, so the old ``age is not None`` guard
        # skipped the watchdog entirely: a consumer that stalls (e.g. a
        # rebalance stall) before its first push would stay wedged forever. Fall
        # back to "seconds since the consumer last connected" so a never-delivered
        # stall is still detected and reconnected.
        now = time.monotonic()
        age = health_monitor.source_age_seconds("kafka")
        stalled_for = age if age is not None else (now - last_reconnect_at)
        if stalled_for > stale_threshold:
            send_alert(
                "kafka.stall",
                f"No Kafka observations for {int(stalled_for)}s (threshold {stale_threshold}s). "
                "Reconnecting consumer; check upstream producer and Confluent topic.",
                level="critical",
                context={
                    "age_seconds": round(stalled_for, 1),
                    "threshold_seconds": stale_threshold,
                    "ever_delivered": age is not None,
                },
                dedup_key="kafka.stall",
            )
            # Force a reconnect at most once per stale window (independent of
            # whether the alert webhook is configured), so a genuinely-idle
            # upstream doesn't cause a reconnect storm every cycle.
            if (now - last_reconnect_at) > stale_threshold and consumer is not None:
                logger.warning(
                    "Kafka stall detected (%ds, ever_delivered=%s) — reconnecting consumer",
                    int(stalled_for), age is not None,
                )
                await run_in_threadpool(_drop_consumer, consumer)
                consumer = None
                last_reconnect_at = now

        await asyncio.sleep(poll_seconds)


def _is_kafka_auth_error(exc: BaseException) -> bool:
    """Heuristic: does this exception look like a Kafka auth/authorization failure?"""
    text = f"{type(exc).__name__} {exc}".lower()
    return any(
        token in text
        for token in ("authentication", "authorization", "sasl", "_authentication", "not authorized", "unauthorized")
    )


def _mark_key(sensor_id: Any, observed_property: Any) -> str | None:
    """High-water mark key ``sensor_id::observed_property``, or None without both.

    The observed property is canonical (``app.sta.canonical.resolve``), so the
    Ohnics Datastreams registered as "pm25" share a key with their "pm2_5"
    readings. A name that is not canonical stays as it is.
    """
    if sensor_id is None or observed_property is None:
        return None
    sensor = str(sensor_id)
    name = str(observed_property).strip()
    if not sensor.strip() or not name:
        return None
    canonical = resolve_canonical(name)
    return f"{sensor}::{canonical.value if canonical is not None else name}"


def _reading_key(reading: Any) -> str:
    """The high-water mark key of a reading."""
    return _mark_key(reading.sensor_id, reading.observed_property) or f"{reading.sensor_id}::{reading.observed_property}"


def _dedup_readings(
    readings: list,
    last_timestamps: dict[str, datetime],
) -> list:
    """The readings not pushed yet: newer than their key's high-water mark, each once.

    A reading at or before the mark of its ``_reading_key`` was pushed before.
    Within the batch a repeat of an earlier reading (same key, timestamp, value
    and sensor name) is dropped as well: the Sensor.Community API sometimes
    lists a sensor twice for one timestamp. Readings of one key and timestamp
    with different values, or with another sensor name, all stay. Co-located
    Sensor.Community sensors of different types no longer share a key: each
    (location, property) has one owner type on the location sensor_id, and
    other types reporting that property use their own
    ``sensor_community-{loc}-{slug}`` (#39). The sensor name in the identity
    still keeps a repeat of another type apart where a key is shared anyway
    (readings parsed without an owner map).
    """
    new = []
    seen: set[tuple[str, datetime, Any, Any]] = set()
    for r in readings:
        key = _reading_key(r)
        last_ts = last_timestamps.get(key)
        if last_ts is not None and r.timestamp <= last_ts:
            continue
        identity = (key, r.timestamp, getattr(r, "value", None), getattr(r, "sensor_name", None))
        if identity in seen:
            continue
        seen.add(identity)
        new.append(r)
    return new


def _first_per_interval(
    readings: list,
    last_timestamps: dict[str, datetime],
    interval_of: Callable[[Any], int],
) -> list:
    """The readings to store when a source keeps one per interval (``storage_interval``), in their order.

    Time is cut into fixed windows of ``interval_of(reading)`` seconds. Of each
    key's readings in a window the earliest is kept, unless the key's high-water
    mark lies in that window: then its reading is stored already, also after a
    restart, as the marks are seeded from FROST. The kept readings are measured
    values with their own timestamps, not means. An interval of 0 keeps all.
    """
    kept: list[int] = []
    first: dict[tuple[str, int, int], int] = {}  # key, interval, window -> index of its earliest reading
    for index, r in enumerate(readings):
        interval = interval_of(r)
        if interval <= 0:
            kept.append(index)
            continue
        key = _reading_key(r)
        window = int(r.timestamp.timestamp() // interval)
        mark = last_timestamps.get(key)
        if mark is not None and window <= int(mark.timestamp() // interval):
            continue
        earliest = first.get((key, interval, window))
        if earliest is None or r.timestamp < readings[earliest].timestamp:
            first[(key, interval, window)] = index
    return [readings[index] for index in sorted([*kept, *first.values()])]


def _update_timestamps(
    readings: list,
    last_timestamps: dict[str, datetime],
) -> None:
    """Advance each key's high-water mark to the newest timestamp pushed for it.

    Sources list readings in any order (Sensor.Community newest first), so a
    mark is the latest timestamp of its key, not the last one listed.
    """
    for r in readings:
        key = _reading_key(r)
        last_ts = last_timestamps.get(key)
        if last_ts is None or r.timestamp > last_ts:
            last_timestamps[key] = r.timestamp


# push_observations reports each reading it found no datastream for as a result
# entry with this message (the routing follow-up adds "unresolved": True). Such
# a reading is neither sent nor dead-lettered.
_NO_DATASTREAM_MESSAGE = "No datastream mapping"


def _is_unresolved(entry: Any) -> bool:
    """Whether a ``push_observations`` result entry is a reading without a datastream."""
    if not isinstance(entry, dict):
        return False
    if entry.get("unresolved") is True:
        return True
    return entry.get("ok") is False and str(entry.get("message") or "").startswith(_NO_DATASTREAM_MESSAGE)


def _primary_push_results(result: Any) -> list[Any] | None:
    """The entries of a ``push_observations`` result for the primary FROST target.

    None when it has none, as in preview mode. A multi-target result lists each
    target's entries; should the primary not be among them, all of them count.
    """
    if not isinstance(result, dict):
        return None
    targets = result.get("targets")
    if isinstance(targets, list):
        listed = [target for target in targets if isinstance(target, dict)]
        primary = (client._primary_base_url() or "").rstrip("/")
        chosen = [t for t in listed if str(t.get("base_url") or "").rstrip("/") == primary] or listed
        return [entry for target in chosen for entry in target.get("results") or []]
    results = result.get("results")
    return list(results) if isinstance(results, list) else None


def _readings_to_mark(readings: list, result: Any) -> list:
    """The pushed readings whose keys' high-water marks may advance.

    Not those of a key that got no datastream on the primary target, as when
    its entity set's registration failed or was deferred: they were not sent and
    are not in the DLQ, so their marks stay, and a later cycle pushes them if
    the source serves them again (inside its look-back window). A reading whose
    POST failed is in the DLQ, which replays it, so its mark advances.
    """
    unresolved = {
        key
        for entry in _primary_push_results(result) or []
        if _is_unresolved(entry) and (key := _mark_key(entry.get("sensor_id"), entry.get("observed_property")))
    }
    if not unresolved:
        return readings
    return [r for r in readings if _reading_key(r) not in unresolved]


# -- Restart seeding ------------------------------------------------------------
# Each polling loop drops readings at or before its high-water mark per
# sensor+property (``_dedup_readings``). The marks live in memory, so after a
# restart they are seeded from FROST: without them every reading still inside a
# source's look-back window is posted again, and FROST stores the duplicates.
_SEED_PAGE_SIZE = 500
_SEED_TIME_BUDGET_SECONDS = 120.0
_SEED_REQUEST_TIMEOUT_SECONDS = 30.0
# A page that fails is asked once more with this fraction of its rows.
_SEED_RETRY_PAGE_DIVISOR = 5
# Each Datastream's newest Observation with its parameters, expanded into the
# page: push_observations writes the sensor_id and observed_property of the
# reading into every Observation's parameters. FROST answers it with one index
# probe per Datastream where OBSERVATIONS is indexed on (DATASTREAM_ID,
# PHENOMENON_TIME_START), as on frost.geo-insights.nl; without that index it
# reads all of each Datastream's Observations. The Datastream's Thing name says
# whether that Observation's station is the Datastream's own (``_same_thing``).
_SEED_NEWEST_OBSERVATION = (
    "Observations($select=phenomenonTime,parameters;$orderby=phenomenonTime desc;$top=1),Thing($select=name)"
)


def _odata_string(value: str) -> str:
    """Quote ``value`` as an OData string literal."""
    return "'" + value.replace("'", "''") + "'"


def _seed_filter(source_name: str) -> str:
    """OData ``$filter`` selecting a polling source's Datastreams.

    Every mapper in ``app/sources`` writes its source's ``source_name`` (lower
    case) to the ``properties.source`` of its Things, so the name is matched in
    lower case and callers may pass "Ohnics". The entity name prefix, when one
    is configured, keeps the selection to this connector's entities on a shared
    server.
    """
    clauses = [f"Thing/properties/source eq {_odata_string(source_name.strip().lower())}"]
    prefix = settings.entity_name_prefix.strip()
    if prefix:
        clauses.insert(0, f"startswith(name,{_odata_string(prefix)})")
    return " and ".join(clauses)


def _phenomenon_time_end(raw: Any) -> datetime | None:
    """End of a ``phenomenonTime`` value as an aware datetime, or None.

    SensorThings v1.1 renders an instant as ``"t"`` and an interval as
    ``"start/end"``; v2.0 renders both as ``{"start": ..., "end": ...}``, an
    instant without ``end``. A time without an offset is taken as UTC.
    """
    if isinstance(raw, dict):
        raw = raw.get("end") or raw.get("start")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        ts = datetime.fromisoformat(raw.strip().rsplit("/", 1)[-1].replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)


def _newest_observation(datastream: Any) -> dict[str, Any] | None:
    """The newest Observation expanded into a Datastream row, or None."""
    observations = datastream.get("Observations") if isinstance(datastream, dict) else None
    if isinstance(observations, list) and observations and isinstance(observations[0], dict):
        return observations[0]
    return None


def _label_key(entity: dict[str, Any], attribute: str) -> str | None:
    """``_mark_key`` of the sensor_id and observed_property in an entity's ``attribute`` object."""
    labels = entity.get(attribute)
    if not isinstance(labels, dict):
        return None
    return _mark_key(labels.get("sensor_id"), labels.get("observed_property"))


def _unprefixed(name: str) -> str:
    """``name`` without the configured entity name prefix."""
    prefix = settings.entity_name_prefix.strip()
    return name[len(prefix):] if prefix and name.startswith(prefix) else name


def _same_thing(observation: dict[str, Any], datastream: dict[str, Any]) -> bool:
    """Whether the reading behind ``observation`` came from the Datastream's own Thing.

    push_observations writes the reading's Thing name, without the entity name
    prefix, into the Observation's ``parameters.thing_name``; the Datastream's
    Thing (expanded by the seed) carries it with the prefix. Both are compared
    without the prefix. An Observation or Datastream without a Thing name never
    matches.
    """
    parameters = observation.get("parameters")
    thing = datastream.get("Thing")
    written = parameters.get("thing_name") if isinstance(parameters, dict) else None
    registered = thing.get("name") if isinstance(thing, dict) else None
    if not isinstance(written, str) or not isinstance(registered, str) or not written.strip():
        return False
    return _unprefixed(written) == _unprefixed(registered)


def _property_of_key(key: str) -> str:
    """The (canonical) observed property of a ``_mark_key``."""
    return key.rpartition("::")[2]


def _entity_id(row: dict[str, Any], fields: FrostODataFields) -> Any:
    """``@iot.id`` (v1.1) or ``id`` (v2.0) of an entity row, or None."""
    for name in (fields.id, "@iot.id", "id"):
        if row.get(name) is not None:
            return row[name]
    return None


def _describe_request_error(exc: Exception) -> str:
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"HTTP {exc.response.status_code}"
    return f"{type(exc).__name__}: {exc}"[:200]


def _seed_timestamps_from_frost(
    source_name: str,
    *,
    page_size: int = _SEED_PAGE_SIZE,
    time_budget_seconds: float = _SEED_TIME_BUDGET_SECONDS,
    request_timeout_seconds: float = _SEED_REQUEST_TIMEOUT_SECONDS,
) -> dict[str, datetime]:
    """Newest phenomenonTime in FROST per ``sensor_id::observed_property`` of a source's readings.

    Seeds a polling loop's high-water marks after a restart. Pages through all
    of the source's Datastreams on the primary target (``_seed_filter``) in id
    order, ``page_size`` per request, continuing after the last id while the
    server reports a next page; works against SensorThings v1.1 and v2.0.

    A mark is keyed on the label push_observations wrote into the newest
    Observation's parameters (``_mark_key``, observed property canonical): the
    key of the reading it was. That is not always the Datastream's own key (its
    properties): Samen Meten keys its Datastreams on the remote Thing's name but
    its readings on the Thing's id. A newest Observation labelled for another
    sensor or property (a TGV or misrouted reading, another KNMI station's)
    marks only its own key, never the Datastream's, and an unlabelled one marks
    nothing: a missing mark re-posts what the source serves again, a wrong one
    drops readings FROST does not hold. That is also why the Datastream's own
    phenomenonTime is not used: FROST keeps it over all rows in the Datastream,
    foreign ones included, and it does not say whose row is newest.

    One exception: a row of the Datastream's own Thing (``_same_thing``:
    ``parameters.thing_name`` is the Thing's name without the entity name
    prefix) and observed property, labelled with an older sensor id of that
    Thing, marks the Datastream's key too. That is the same station's reading
    under an id that was moved since: ``scripts/migrate_knmi_sensor_ids.py``
    moves KNMI Datastreams from ``knmi-<position>`` to WIGOS ids and leaves
    the Observations' labels; without this mark every KNMI Datastream's latest
    value is posted again under the new label, a row that duplicate cleanup
    cannot pair with the original. Such a mark fills only a key that no row is
    labelled with: a key's own rows always decide its mark (for Samen Meten,
    whose Datastream keys no reading uses, the extra mark is never read).

    Best effort and bounded: a page that fails is asked once more with a fifth
    of its rows; when that fails too, or ``time_budget_seconds`` are used up,
    the sweep stops, keeps what it has and never raises. A partial seed only
    means that readings for the Datastreams it did not reach may be posted again.
    """
    base = (client._http.primary_base_url or "").rstrip("/")
    if not base:
        return {}
    stack = client._target_stack_for_url(base)
    fields = stack.fields if stack else odata_fields_for("1.1")
    headers = client._headers_for_url(base)
    url = f"{base}{settings.datastreams_path}"
    source_filter = _seed_filter(source_name)

    started = time.monotonic()
    deadline = started + time_budget_seconds
    timestamps: dict[str, datetime] = {}
    # Datastream keys marked by their own Thing's rows under an older sensor id.
    inherited: dict[str, datetime] = {}
    last_id: Any = None
    top = max(1, page_size)
    asking_again = False
    retries: list[str] = []
    pages = datastreams = own_key = other_key = earlier_id = unlabelled = without_observations = 0
    stopped: str | None = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            stopped = f"time budget of {time_budget_seconds:g}s used up"
            break
        page_filter = source_filter
        if last_id is not None:
            literal = str(last_id) if isinstance(last_id, int) else _odata_string(str(last_id))
            page_filter = f"{source_filter} and {fields.id} gt {literal}"
        params = {
            "$filter": page_filter,
            "$select": f"{fields.id},properties",
            "$orderby": f"{fields.id} asc",
            "$top": str(top),
            "$expand": _SEED_NEWEST_OBSERVATION,
        }
        try:
            response = requests.get(
                url, params=params, headers=headers, timeout=min(request_timeout_seconds, remaining)
            )
            response.raise_for_status()
            body = response.json()
            page = body["value"]
            if not isinstance(page, list):
                raise TypeError("'value' is not a list")
        except Exception as exc:
            reason = _describe_request_error(exc)
            if not asking_again:
                asking_again = True
                top = max(1, top // _SEED_RETRY_PAGE_DIVISOR)
                retries.append(f"page {pages + 1} asked again with {top} rows after {reason}")
                continue
            stopped = f"page {pages + 1} failed: {reason}"
            break
        asking_again = False
        pages += 1
        for ds in page:
            datastreams += 1
            newest = _newest_observation(ds)
            ts = _phenomenon_time_end(newest.get("phenomenonTime")) if newest is not None else None
            if newest is None or ts is None:
                without_observations += 1
                continue
            key = _label_key(newest, "parameters")
            if key is None:
                unlabelled += 1
                continue
            datastream_key = _label_key(ds, "properties")
            if key == datastream_key:
                own_key += 1
            else:
                other_key += 1
                if (
                    datastream_key is not None
                    and _property_of_key(key) == _property_of_key(datastream_key)
                    and _same_thing(newest, ds)
                ):
                    earlier_id += 1
                    if datastream_key not in inherited or ts > inherited[datastream_key]:
                        inherited[datastream_key] = ts
            # Several Datastreams can hold rows of one key: keep the newest.
            if key not in timestamps or ts > timestamps[key]:
                timestamps[key] = ts
        if not (body.get(fields.next_link) or body.get("@iot.nextLink") or body.get("@nextLink")):
            break
        next_id = _entity_id(page[-1], fields) if page and isinstance(page[-1], dict) else None
        if next_id is None or next_id == last_id:
            stopped = f"page {pages} gives no id to continue after"
            break
        last_id = next_id

    # A key's own rows decide its mark; an inherited one only fills a key without any.
    for datastream_key, ts in inherited.items():
        timestamps.setdefault(datastream_key, ts)

    counts = (
        f"{datastreams} datastreams in {pages} page(s); newest Observation labelled with the datastream's "
        f"key: {own_key}, with another key: {other_key}, unlabelled: {unlabelled}, none: {without_observations}; "
        f"of the other keys, the datastream's Thing and property under an older sensor id: {earlier_id}; "
        f"{time.monotonic() - started:.1f}s"
    )
    if retries:
        counts += "; " + "; ".join(retries)
    if stopped:
        logger.warning(
            "Seeded %d timestamps from FROST for %s, incomplete (%s; %s): readings for the "
            "datastreams not reached may be posted again",
            len(timestamps), source_name, stopped, counts,
        )
    elif retries:
        logger.warning("Seeded %d timestamps from FROST for %s (%s)", len(timestamps), source_name, counts)
    else:
        logger.info("Seeded %d timestamps from FROST for %s (%s)", len(timestamps), source_name, counts)
    return timestamps


# -- Entity set registration ----------------------------------------------------
# A polling loop registers the entity sets its source reports before it pushes
# their readings: at startup the sets known then, and in every cycle with
# readings the sets discovered since, plus those whose registration failed.
_REGISTRATION_FAILURES_BEFORE_DEFERRING = 3


def _entity_set_datastream_keys(entity_set: dict[str, Any]) -> frozenset[str]:
    """``sensor_id::observed_property`` of every Datastream an entity set defines."""
    return frozenset(
        f"{sensor.get('sensor_id')}::{observed_property}"
        for sensor in entity_set.get("sensors") or []
        if isinstance(sensor, dict)
        for observed_property in sensor.get("observed_properties") or []
    )


def _entity_set_name(entity_set: dict[str, Any]) -> str:
    """An entity set's Thing name, or its site_key when it has none: how logs name a set."""
    thing = entity_set.get("thing")
    name = thing.get("name") if isinstance(thing, dict) else None
    return str(name) if name else str(entity_set.get("site_key"))


def _entity_set_identity(entity_set: dict[str, Any]) -> str:
    """Which entity set this is: its site_key and Thing name.

    Most sources give all of their sets one site_key ("samen_meten",
    "luchtmeetnet", "nl" for KNMI, "delft" for Ohnics, "bro", "tgv" for
    Levellog, one per city for Meet je Stad), and the client registers a Thing
    by its name, so the pair tells the sets apart.
    """
    return f"{entity_set.get('site_key')}::{_entity_set_name(entity_set)}"


def _registration_complete(result: Any) -> bool:
    """Whether ``client.register_entity_set`` registered a whole set on the primary target.

    The client reports a failed Thing as ``primary_ok`` false and a failed
    Location, Sensor or Datastream as a missing id; it skips observed
    properties that are not canonical, which therefore do not count. Without a
    FROST target it only previews, and there is nothing to register.
    """
    if not isinstance(result, dict):
        return False
    if result.get("mode") == "preview":
        return True
    if result.get("mode") != "live" or not result.get("primary_ok"):
        return False
    ids = [result.get("thing_id"), result.get("location_id")]
    ids += list((result.get("sensor_ids") or {}).values())
    ids += list((result.get("datastream_ids") or {}).values())
    return all(ids)


@dataclass
class _EntitySetRegistry:
    """The entity sets a polling loop registered on the primary FROST target.

    Both maps are kept per set (``_entity_set_identity``), not per site_key,
    which most sources share across all of their sets. ``registered`` maps a set
    to the datastream keys its registrations covered, so a set that gains a
    sensor or an observed property counts as new again. ``failures`` counts a
    set's failed registrations since its last complete one.
    """

    registered: dict[str, frozenset[str]] = field(default_factory=dict)
    failures: dict[str, int] = field(default_factory=dict)

    def is_registered(self, entity_set: dict[str, Any]) -> bool:
        covered = self.registered.get(_entity_set_identity(entity_set))
        return covered is not None and _entity_set_datastream_keys(entity_set) <= covered

    def pending(self, entity_sets: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The sets not registered yet; those that failed more often go later, so
        sets that keep failing cannot hold up new ones."""
        return sorted(
            (entity_set for entity_set in entity_sets if not self.is_registered(entity_set)),
            key=lambda entity_set: self.failures.get(_entity_set_identity(entity_set), 0),
        )

    def record(self, entity_set: dict[str, Any], complete: bool) -> None:
        identity = _entity_set_identity(entity_set)
        if complete:
            covered = self.registered.get(identity, frozenset())
            self.registered[identity] = covered | _entity_set_datastream_keys(entity_set)
            self.failures.pop(identity, None)
        else:
            self.failures[identity] = self.failures.get(identity, 0) + 1


async def _register_new_entity_sets(
    source: Any, registry: _EntitySetRegistry, entity_sets: list[dict[str, Any]] | None = None
) -> int:
    """Register the source's entity sets that ``registry`` does not have yet.

    ``entity_sets`` narrows them to those (a batch's, ``_batch_entity_sets``);
    by default all of ``source.entity_sets()``.

    Returns how many stay unregistered: those whose registration failed, and,
    after ``_REGISTRATION_FAILURES_BEFORE_DEFERRING`` failures in a row (the
    target is probably down), the rest. The next call tries them again. Logs
    name the sets by their Thing names.

    A source's first registration defers as well: it is the longest one (every
    set of the source after a restart, 1,500+ for Sensor.Community), so against
    a FROST that hangs it would hold the loop for one request timeout per set.
    The readings of deferred sets lose nothing by it where the source serves
    them again: they get no datastream, so their marks stay (``_readings_to_mark``).
    """
    pending = registry.pending(source.entity_sets() if entity_sets is None else entity_sets)
    if not pending:
        return 0
    logger.info("%s: registering %d new entity sets in FROST", source.source_name, len(pending))
    failed: list[str] = []
    failures_in_a_row = deferred = 0
    for index, entity_set in enumerate(pending):
        if failures_in_a_row >= _REGISTRATION_FAILURES_BEFORE_DEFERRING:
            deferred = len(pending) - index
            break
        try:
            result = await run_in_threadpool(client.register_entity_set, entity_set)
        except Exception:
            logger.warning(
                "%s: registering entity set %s raised", source.source_name, _entity_set_name(entity_set), exc_info=True
            )
            result = None
        complete = _registration_complete(result)
        registry.record(entity_set, complete)
        if complete:
            failures_in_a_row = 0
        else:
            failures_in_a_row += 1
            failed.append(_entity_set_name(entity_set))
    if failed or deferred:
        logger.warning(
            "%s: %d of %d new entity sets not registered (%d failed%s); retrying next cycle: %s",
            source.source_name,
            len(failed) + deferred,
            len(pending),
            len(failed),
            f", {deferred} deferred after {failures_in_a_row} failures in a row" if deferred else "",
            ", ".join(failed[:5]) + (", ..." if len(failed) > 5 else ""),
        )
    else:
        logger.info("%s: registered %d new entity sets", source.source_name, len(pending))
    return len(failed) + deferred


def _stale_seconds_override(source_name: str) -> int:
    """A polling source's stall threshold set in the environment, or 0 to derive it."""
    overrides = {"samen_meten": settings.samen_meten_stale_seconds}
    return max(0, overrides.get(source_name, 0))


def _polling_stale_threshold(source_name: str, poll_seconds: int) -> int:
    """Seconds of no data after which a polling source is considered stalled.

    Its poll interval plus the grace, plus twice the longest wait for data in its
    last cycle that delivered: a source whose cycle takes long goes that long
    without data in normal operation. Twice, because the stretch from one
    cycle's last delivery to the next cycle's first spans the end of the one and
    the start of the other, with the poll interval between them. A cycle that
    delivered nothing does not count, so a stall cannot widen its own threshold.
    An override from the environment (``_stale_seconds_override``) wins.
    """
    override = _stale_seconds_override(source_name)
    if override:
        return override
    from app.services.health_monitor import health_monitor

    wait = health_monitor.source_longest_wait(source_name) or 0.0
    return int(poll_seconds + max(0, settings.freshness_grace_seconds) + 2 * wait)


class _CycleWaits:
    """The longest stretch of a polling cycle without data reaching FROST.

    Measured from the cycle's start to its first delivery, between deliveries,
    and from its last delivery to the cycle's end.
    """

    def __init__(self) -> None:
        self._last = time.monotonic()
        self._longest = 0.0
        self.delivered = False

    def delivery(self) -> None:
        now = time.monotonic()
        self._longest = max(self._longest, now - self._last)
        self._last = now
        self.delivered = True

    def longest(self) -> float:
        return max(self._longest, time.monotonic() - self._last)


def _reading_batches(source: Any) -> AsyncGenerator[list[Any], None]:
    """A cycle's readings in batches: the source's own, or ``fetch_readings()`` as one."""
    fetch_batches = getattr(source, "fetch_reading_batches", None)
    if fetch_batches is None:
        return _one_batch(source)
    batches: AsyncGenerator[list[Any], None] = fetch_batches()
    return batches


async def _one_batch(source: Any) -> AsyncGenerator[list[Any], None]:
    yield await source.fetch_readings()


def _batch_entity_sets(source: Any, readings: list[Any]) -> list[dict[str, Any]] | None:
    """The entity sets a batch's push needs registered, or None for all of the source's.

    A source that pushes a cycle in several batches (Samen Meten) names the sets
    of each batch's readings (``entity_sets_for``), so a batch does not wait for
    the registration of every set the source knows; the loop registers the rest
    after the cycle's last batch. For any other source a batch needs them all.
    """
    return source.entity_sets_for(readings) if _registers_per_batch(source) else None


def _share_marks(source: Any, marks: dict[str, datetime]) -> None:
    """Give a source that reads from them (``use_marks``, Samen Meten) the loop's live high-water marks.

    A Samen Meten Datastream without a fetched timestamp starts reading at its
    mark, the newest observation in FROST, instead of an hour before the cycle
    (#47). The dict is the loop's own, so marks advanced by later pushes count.
    """
    use_marks = getattr(source, "use_marks", None)
    if callable(use_marks):
        use_marks(marks)


def _registers_per_batch(source: Any) -> bool:
    """Whether a batch registers only its own readings' entity sets (``_batch_entity_sets``)."""
    return callable(getattr(source, "entity_sets_for", None))


async def _polling_ingest_loop(source):
    """Background loop for a REST API polling source."""
    from app.services.health_monitor import health_monitor

    poll_seconds = source.poll_interval()
    health_name = source.source_name.lower()
    interval_of = getattr(source, "storage_interval", None)
    override = _stale_seconds_override(health_name)
    logger.info(
        "Polling loop started for %s (every %ds, stall threshold %s)",
        source.source_name,
        poll_seconds,
        f"{override}s, set in the environment"
        if override
        else f"{_polling_stale_threshold(health_name, poll_seconds)}s "
        "plus twice the longest wait for data in its last cycle",
    )

    # Eager registration: register entities before the first data fetch so we
    # don't lose readings if the first fetch succeeds but registration would
    # have been the next step.
    registry = _EntitySetRegistry()
    if source.entity_sets():
        for attempt in range(1, 4):
            logger.info("%s: eagerly registering entity sets in FROST (attempt %d)", source.source_name, attempt)
            if not await _register_new_entity_sets(source, registry):
                break
            if attempt < 3:
                await asyncio.sleep(10)
    else:
        logger.info("%s: no static entity sets; will register on first data fetch", source.source_name)

    # Seed from FROST so we don't re-push observations after a restart
    last_timestamps = await run_in_threadpool(
        _seed_timestamps_from_frost, source.source_name
    )
    _share_marks(source, last_timestamps)

    while True:
        waits = _CycleWaits()
        try:
            # Most sources deliver a cycle in one batch; Samen Meten in several,
            # while it fetches. A push that raises ends the cycle and its fetch.
            async with aclosing(_reading_batches(source)) as batches:
                async for readings in batches:
                    if not readings:
                        continue
                    # Register the entity sets discovered since the last push, and
                    # retry those that failed, before pushing their readings.
                    thinned = 0
                    registered_before = bool(registry.registered)
                    await _register_new_entity_sets(source, registry, _batch_entity_sets(source, readings))
                    if registry.registered and not registered_before and not last_timestamps:
                        # Nothing was seeded at startup; seed now that the entities exist.
                        last_timestamps = await run_in_threadpool(
                            _seed_timestamps_from_frost, source.source_name
                        )
                        _share_marks(source, last_timestamps)

                    # Only push if entities are registered or we have cached IDs
                    # from a previous run. Pushing before registration generates
                    # thousands of DLQ entries on first boot for no reason.
                    if not registry.registered and not last_timestamps:
                        logger.info(
                            "%s: skipping push (%d readings) — entities not yet registered",
                            source.source_name, len(readings),
                        )
                        new_readings = []
                    else:
                        new_readings = _dedup_readings(readings, last_timestamps)
                        if interval_of is not None:
                            unseen = len(new_readings)
                            new_readings = _first_per_interval(new_readings, last_timestamps, interval_of)
                            thinned = unseen - len(new_readings)
                        if not new_readings:
                            logger.debug(
                                "%s: all %d readings already pushed, skipping", source.source_name, len(readings)
                            )
                    if new_readings:
                        def _do_push(nr: list = new_readings, ps: str = health_name) -> dict:
                            return client.push_observations(nr, source=ps)

                        # A push that raises advances no mark (the next cycle
                        # tries again), and one that leaves readings without a
                        # datastream on the primary target advances none of theirs.
                        result = await run_in_threadpool(_do_push)
                        marked = _readings_to_mark(new_readings, result)
                        _update_timestamps(marked, last_timestamps)
                        health_monitor.record_source_success(health_name)
                        waits.delivery()
                        logger.info(
                            "%s push: readings=%d new=%d pushed=%s%s%s",
                            source.source_name,
                            len(readings),
                            len(new_readings),
                            result.get("total_sent", 0),
                            f" without_datastream={len(new_readings) - len(marked)} (their marks stay)"
                            if len(marked) < len(new_readings)
                            else "",
                            f" not_stored={thinned} (one per storage interval)" if thinned else "",
                        )
            if _registers_per_batch(source):
                # The batches registered the sets of their readings; now the
                # rest (Things without new readings this cycle).
                await _register_new_entity_sets(source, registry)
        except Exception as exc:
            logger.exception("%s polling cycle failed", source.source_name)
            health_monitor.record_source_error(health_name, f"{type(exc).__name__}: {exc}")

        if waits.delivered:
            health_monitor.record_source_wait(health_name, waits.longest())

        # Stall watchdog — mirrors the Kafka watchdog pattern. Fires when the
        # source hasn't delivered fresh data for longer than its stall threshold
        # (_polling_stale_threshold). Unlike Kafka there's no consumer to
        # reconnect, so the action is alert-only; the poller will keep retrying
        # on the next cycle regardless.
        stale_threshold = _polling_stale_threshold(health_name, poll_seconds)
        age = health_monitor.source_age_seconds(health_name)
        if age is not None and age > stale_threshold:
            from app.services.alerting import send_alert
            send_alert(
                f"{health_name}.stall",
                f"No {source.source_name} observations for {int(age)}s "
                f"(threshold {stale_threshold}s). Check upstream API availability.",
                level="warning",
                context={
                    "age_seconds": round(age, 1),
                    "threshold_seconds": stale_threshold,
                    "api_url": (getattr(source, '_client', None) and "configured") or "unknown",
                },
                dedup_key=f"{health_name}.stall",
            )

        await asyncio.sleep(poll_seconds)


def _get_enabled_polling_sources() -> list:
    """Instantiate and return all enabled polling sources."""
    sources: list = []

    from app.services.ohnics_source import OhnicsPollingSource
    ohnics = OhnicsPollingSource()
    if ohnics.is_enabled():
        sources.append(ohnics)

    from app.services.levellog_source import LevellogPollingSource
    levellog = LevellogPollingSource()
    if levellog.is_enabled():
        sources.append(levellog)

    from app.services.luchtmeetnet_source import LuchtmeetnetPollingSource
    luchtmeetnet = LuchtmeetnetPollingSource()
    if luchtmeetnet.is_enabled():
        sources.append(luchtmeetnet)

    from app.services.sensor_community_source import SensorCommunityPollingSource
    sensor_community = SensorCommunityPollingSource()
    if sensor_community.is_enabled():
        sources.append(sensor_community)

    from app.services.meet_je_stad_source import MeetJeStadPollingSource
    meet_je_stad = MeetJeStadPollingSource()
    if meet_je_stad.is_enabled():
        sources.append(meet_je_stad)

    from app.services.bro_groundwater_source import BROGroundwaterPollingSource
    bro = BROGroundwaterPollingSource()
    if bro.is_enabled():
        sources.append(bro)

    from app.services.samen_meten_source import SamenMetenPollingSource
    samen_meten = SamenMetenPollingSource()
    if samen_meten.is_enabled():
        sources.append(samen_meten)

    from app.services.knmi_weather_source import KNMIWeatherPollingSource
    knmi_weather = KNMIWeatherPollingSource()
    if knmi_weather.is_enabled():
        sources.append(knmi_weather)

    return sources


async def _failed_replay_loop():
    """Periodically replay dead-lettered observations back to FROST targets.

    Self-healing: when a pass hits its per-pass line cap and more remain, the
    loop comes back sooner (``min(interval, 60s)``) to drain faster instead of
    waiting the full interval. If the backlog stays above the configured alert
    threshold, a deduplicated alert fires so a stuck DLQ surfaces.
    """
    from app.services.alerting import send_alert

    interval = max(60, settings.failed_replay_interval_seconds)
    logger.info("DLQ replay loop started (every %ds, max %d/pass)", interval, settings.failed_replay_max_lines)
    drain_fast = False
    backlog_alerting = False
    while True:
        await asyncio.sleep(min(interval, 60) if drain_fast else interval)
        try:
            summary = await run_in_threadpool(
                client.replay_failed_observations, settings.failed_replay_max_lines
            )
            replayed = summary.get("replayed", 0)
            remaining = summary.get("remaining", 0)
            dropped = summary.get("dropped", 0)
            if replayed or remaining or dropped:
                logger.info("DLQ replay: %s replayed, %s dropped, %s remaining", replayed, dropped, remaining)
            # More than one pass' worth is still queued — come back sooner.
            drain_fast = remaining >= settings.failed_replay_max_lines
            alert_threshold = settings.failed_replay_backlog_alert
            if alert_threshold > 0 and remaining >= alert_threshold:
                backlog_alerting = True
                send_alert(
                    "dlq.backlog",
                    f"Dead-letter queue not draining: {remaining} observations still "
                    f"queued after a replay pass (threshold {alert_threshold}).",
                    level="warning",
                    context={"remaining": remaining, "replayed": replayed, "dropped": dropped},
                    dedup_key="dlq.backlog",
                )
            elif backlog_alerting and remaining == 0:
                backlog_alerting = False
                send_alert(
                    "dlq.backlog",
                    "Dead-letter queue drained — all replayed observations delivered.",
                    level="info",
                    context={"remaining": 0},
                    dedup_key="dlq.backlog",
                    force=True,
                )
        except Exception:
            logger.exception("DLQ replay pass failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    tasks = []
    has_frost_target = bool(settings.sensorthings_base_url or settings.sensorthings_base_urls)

    # --- Validation harness (14-day Geonovum SLO test) ---
    # Configure the recorder before ingest starts so the very first push cycle
    # is captured. When VALIDATION_HARNESS_ENABLED=false this is a no-op.
    from app.services.validation import recorder as validation_recorder
    from app.services.validation.collector import snapshot_loop as _validation_snapshot_loop

    validation_recorder.configure(
        enabled=settings.validation_harness_enabled,
        data_dir=settings.validation_data_dir,
        events_max_bytes=settings.validation_events_max_bytes,
        incidents_max_bytes=settings.validation_incidents_max_bytes,
        sample_reservoir_size=settings.validation_sample_reservoir_size,
    )

    # Start the background FROST push worker before the ingest loops so they can
    # hand off immediately (Phase 2 decoupling).
    if settings.frost_async_push_enabled and has_frost_target:
        from app.services.frost_worker import frost_worker

        frost_worker.start(
            settings.frost_worker_queue_max,
            settings.frost_worker_coalesce_max,
            settings.frost_worker_backlog_alert_ratio,
        )

    # Warm the datastream-id cache so the first cycles don't do a serial live
    # OData lookup per reading (Phase 1c). Best-effort; never blocks startup.
    if has_frost_target:
        try:
            warmed = await run_in_threadpool(client.warm_datastream_cache)
            logger.info("Datastream cache warm-up complete (%d ids)", warmed)
        except Exception:
            logger.warning("Datastream cache warm-up failed (non-fatal)", exc_info=True)

    if settings.kafka_tgv_enabled:
        tasks.append(asyncio.create_task(_kafka_ingest_loop()))

    for source in _get_enabled_polling_sources():
        tasks.append(asyncio.create_task(_polling_ingest_loop(source)))

    if settings.failed_replay_enabled and has_frost_target:
        tasks.append(asyncio.create_task(_failed_replay_loop()))

    # Start the validation snapshot loop last so all sources are up.
    if settings.validation_harness_enabled:
        tasks.append(asyncio.create_task(_validation_snapshot_loop()))
        validation_recorder.record_incident(
            kind="app_start",
            level="info",
            context={"has_frost_target": has_frost_target, "kafka_enabled": settings.kafka_tgv_enabled},
        )

    yield
    for t in tasks:
        t.cancel()
    # Drain and stop the FROST worker so in-flight readings are flushed on a
    # graceful shutdown instead of lost.
    if settings.frost_async_push_enabled and has_frost_target:
        from app.services.frost_worker import frost_worker

        await run_in_threadpool(frost_worker.stop)


app = FastAPI(
    title=settings.connector_name,
    version="0.1.0",
    description="Climate-adaptation proof of concept for connecting TGV and Blijdorp sensors to a central OGC SensorThings API server.",
    lifespan=lifespan,
)

SENSOR_IMAGES_DIR = Path("data/sensor_images")
SENSOR_IMAGES_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static/sensor-images", StaticFiles(directory=str(SENSOR_IMAGES_DIR)), name="sensor-images")

app.include_router(health_router)
app.include_router(connector_router)

from app.routes.validation import router as _validation_router  # noqa: E402

app.include_router(_validation_router)


@app.get("/frost/status")
def frost_status() -> dict:
    return client.check_frost_status()


@app.get("/frost/capabilities")
def frost_capabilities() -> dict:
    return client.check_capabilities()
