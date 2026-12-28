"""Reads the project links in the monitoring schema of the Supabase project, for the FROST keep list.

Runs INSIDE a container on server 1 that already holds DATABASE_URL, script on stdin, so nothing
is copied in and no credential leaves the container (plan docs/designs/frost-partition-upkeep.md,
section 5): the legacy monitoring's, or after the platform cutover production's platform api
(api-prod, production_reader in /etc/frost-keeplist.conf). Both images have psycopg2 and both
read the same project and tables: the platform writes its links to monitoring.sensors too.

    docker exec -i geo-insights-monitoring-1 python3 - < keeplist_read.py

Started by deploy/frost/frost-keeplist-sync, which checks the result and sends it to FROST's
geo_retention.apply_sync. One read-only transaction (statement_timeout 30 s) over
monitoring.sensors and monitoring.frost_project_mappings. Prints ONE JSON object on stdout:

    {"ref": "<Supabase project ref>", "ref_other": <ref named by SUPABASE_URL when it differs, else null>,
     "rows": [<link rows in apply_sync's shape>],
     "counts": {"legacy": n, "platform": n, "unreadable": n, "unlinked": n}}

Link rows (keys of geo_retention.linked_raw):
- a sensor whose metadata has frost_source: source 'platform' (the platform's links);
- a sensor with a datastream id (column or metadata) but no frost_source: source 'legacy';
- every frost_project_mappings row: source 'legacy', by Thing name (ds_id null).
A link this script cannot read (a datastream id that is not a whole number, two ids that
disagree, a server URL without a host...) is NOT dropped: it is sent with every identifying
field empty, so apply_sync records it as 'mismatch:empty' and the sync FAILs, and it is counted
in counts.unreadable, which frost-keeplist-sync also turns into a FAIL. Sensors with no FROST
identity at all (hand-made sensors) are only counted (counts.unlinked).

It never prints DATABASE_URL, a password or any other environment value; only the project ref
(public: it is in every Supabase URL). On error it prints the exception type, and for an error
the database raised its SQLSTATE and primary message, on stderr, and exits non-zero.
Standard library at import time; psycopg2 (in the monitoring and platform api images) is imported in main().
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable, Iterable, Mapping
from typing import Any, TextIO
from urllib.parse import urlsplit

# monitoring's settings.frost_entity_prefix: frost_project_mappings.thing_name is stored without it.
THING_PREFIX = "GEO_"
MAX_BIGINT = 2**63 - 1
ROW_KEYS = (
    "source",
    "project_id",
    "sensor_id",
    "ds_id",
    "claimed_thing_id",
    "claimed_thing_name",
    "claimed_location",
    "claimed_server",
    "claimed_source",
)

SENSORS_SQL = """\
select id::text, project_id::text, frost_datastream_id::text, server_url, metadata::text
from monitoring.sensors order by id"""
MAPPINGS_SQL = """\
select id::text, project_id::text, server_url, thing_name
from monitoring.frost_project_mappings order by id"""

_REF = r"[a-z0-9]{20}"  # a Supabase project ref


class Unreadable(ValueError):
    """A link this script cannot turn into a row apply_sync can check."""


def ref_from_database_url(url: str | None) -> str | None:
    """The project ref in a Supabase DATABASE_URL: the pooler's user ``postgres.<ref>``, or the
    direct host ``db.<ref>.supabase.co``. Key=value DSNs too. None when neither is there."""
    if not url:
        return None
    user = host = None
    if "://" in url:
        try:
            parts = urlsplit(url)
            user, host = parts.username, parts.hostname
        except ValueError:
            user = host = None
    else:
        m = re.search(r"(?:^|\s)user\s*=\s*'?([^\s']+)", url)
        user = m[1] if m else None
        m = re.search(r"(?:^|\s)host\s*=\s*'?([^\s']+)", url)
        host = m[1] if m else None
    m = re.fullmatch(rf"postgres\.({_REF})", user or "")
    if m:
        return m[1]
    m = re.fullmatch(rf"db\.({_REF})\.supabase\.co", (host or "").lower())
    return m[1] if m else None


def ref_from_supabase_url(url: str | None) -> str | None:
    """The project ref in SUPABASE_URL (``https://<ref>.supabase.co``)."""
    if not url:
        return None
    try:
        host = urlsplit(url if "://" in url else "//" + url).hostname or ""
    except ValueError:
        return None
    m = re.fullmatch(rf"({_REF})\.supabase\.co", host.lower())
    return m[1] if m else None


def refs(database_url: str | None, supabase_url: str | None) -> tuple[str | None, str | None]:
    """(ref, other): the ref of the database actually read, from DATABASE_URL only (SUPABASE_URL
    names the REST API, not necessarily the database the links come from), and SUPABASE_URL's ref
    when it names a different project. A DATABASE_URL without a ref gives None: the sync FAILs."""
    db_ref, api_ref = ref_from_database_url(database_url), ref_from_supabase_url(supabase_url)
    return db_ref, (api_ref if api_ref and api_ref != db_ref else None)


def to_id(value: Any) -> int | None:
    """A FROST @iot.id from JSON or text: a positive whole number within bigint, else Unreadable.
    None/'' stand for "not given"."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise Unreadable("a boolean id")
    whole = (
        isinstance(value, int)
        or (isinstance(value, float) and value.is_integer())
        or (isinstance(value, str) and re.fullmatch(r"\s*[0-9]+\s*", value) is not None)
    )
    if not whole:
        raise Unreadable("an id that is not a whole number")
    n = int(value)
    if not 0 < n <= MAX_BIGINT:
        raise Unreadable("an id out of range")
    return n


def host_of(url: Any) -> str | None:
    """The lower-case host name of a server URL (no scheme, port or path); None for "this server"
    (null or empty). Unreadable when there is a URL but no host in it."""
    if url is None or (isinstance(url, str) and not url.strip()):
        return None
    if not isinstance(url, str):
        raise Unreadable("a server that is not text")
    text = url.strip()
    try:
        host = urlsplit(text if "://" in text else "//" + text).hostname
    except ValueError:
        host = None
    if not host or not re.fullmatch(r"[a-z0-9.-]+", host):
        raise Unreadable("a server URL without a host name")
    return host


def _text(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise Unreadable("a text field that is not text")
    return value


def _row(**fields: Any) -> dict[str, Any]:
    out: dict[str, Any] = dict.fromkeys(ROW_KEYS)
    out.update(fields)
    return out


def _metadata(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise Unreadable("metadata that is not JSON") from exc
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise Unreadable("metadata that is not a JSON object")
    return value


def _same_id(column: Any, meta: Any) -> int | None:
    a, b = to_id(column), to_id(meta)
    if a is not None and b is not None and a != b:
        raise Unreadable("two different datastream ids")
    return a if a is not None else b


def sensor_row(
    sensor_id: str | None, project_id: str | None, ds_column: Any, server_url: Any, metadata: Any
) -> dict[str, Any] | None:
    """One monitoring.sensors row as a link row; None when it has no FROST identity at all.
    Raises Unreadable for a link it cannot read (the caller sends it as a bad row)."""
    meta = _metadata(metadata)
    platform = "frost_source" in meta
    if not platform and ds_column in (None, "") and meta.get("frost_datastream_id") in (None, ""):
        return None
    ds_id = _same_id(ds_column, meta.get("frost_datastream_id"))
    if ds_id is None:
        raise Unreadable("a link without a datastream id")
    # A NULL server_url (and no metadata server) means this FROST server.
    server = host_of(server_url if server_url not in (None, "") else meta.get("server"))
    return _row(
        source="platform" if platform else "legacy",
        project_id=project_id,
        sensor_id=sensor_id,
        ds_id=ds_id,
        claimed_thing_id=to_id(meta.get("frost_thing_id")),
        # monitoring's own ingest kept the raw Thing name (with GEO_); the platform does not set it
        claimed_thing_name=_text(meta.get("frost_thing_name")),
        claimed_server=server,
        claimed_source=_text(meta.get("frost_source")) if platform else None,
    )


def mapping_row(project_id: str | None, server_url: Any, thing_name: Any) -> dict[str, Any]:
    """One monitoring.frost_project_mappings row: a link by Thing name, on the server it names.
    The table stores the name without the GEO_ prefix; FROST's THINGS."NAME" has it."""
    name = _text(thing_name)
    if name is None or not name.strip():
        raise Unreadable("a mapping without a Thing name")
    if not name.startswith(THING_PREFIX):
        name = THING_PREFIX + name
    return _row(source="legacy", project_id=project_id, claimed_thing_name=name, claimed_server=host_of(server_url))


def _bad_row(source: str, project_id: Any, sensor_id: Any) -> dict[str, Any]:
    """A link that could not be read, sent with nothing to resolve by: apply_sync marks it
    'mismatch:empty', so it fails the sync instead of vanishing."""
    return _row(
        source=source,
        project_id=project_id if isinstance(project_id, str) else None,
        sensor_id=sensor_id if isinstance(sensor_id, str) else None,
    )


def build(
    sensors: Iterable[tuple[Any, ...]],
    mappings: Iterable[tuple[Any, ...]],
    ref: str | None,
    ref_other: str | None = None,
) -> dict[str, Any]:
    """The JSON this script prints, from the rows of SENSORS_SQL and MAPPINGS_SQL."""
    rows: list[dict[str, Any]] = []
    unreadable = unlinked = 0
    for sensor_id, project_id, ds_column, server_url, metadata in sensors:
        try:
            row = sensor_row(sensor_id, project_id, ds_column, server_url, metadata)
        except Unreadable:
            unreadable += 1
            try:
                platform = "frost_source" in _metadata(metadata)
            except Unreadable:
                platform = False
            rows.append(_bad_row("platform" if platform else "legacy", project_id, sensor_id))
            continue
        if row is None:
            unlinked += 1
        else:
            rows.append(row)
    for _mapping_id, project_id, server_url, thing_name in mappings:
        try:
            rows.append(mapping_row(project_id, server_url, thing_name))
        except Unreadable:
            unreadable += 1
            rows.append(_bad_row("legacy", project_id, None))
    counts = {
        "legacy": sum(r["source"] == "legacy" for r in rows),
        "platform": sum(r["source"] == "platform" for r in rows),
        "unreadable": unreadable,
        "unlinked": unlinked,
    }
    return {"ref": ref, "ref_other": ref_other, "rows": rows, "counts": counts}


def describe_error(exc: BaseException) -> str:
    """The exception type, plus SQLSTATE and primary message for an error the database raised.
    Never str(exc): a connection error's text can carry the host and user of the DSN."""
    text = type(exc).__name__
    code = getattr(exc, "pgcode", None)
    if isinstance(code, str) and re.fullmatch(r"[0-9A-Z]{5}", code):
        primary = getattr(getattr(exc, "diag", None), "message_primary", None)
        text += f" {code}" + (f": {' '.join(primary.split())[:200]}" if isinstance(primary, str) else "")
    return text


def read(connect: Callable[..., Any], dsn: str) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    conn = connect(dsn, connect_timeout=15, application_name="frost-keeplist-read")
    try:
        cur = conn.cursor()
        # one snapshot for both reads: a link moved between them must not vanish from both
        cur.execute("set transaction isolation level repeatable read, read only")
        cur.execute("set local statement_timeout = '30s'")
        cur.execute(SENSORS_SQL)
        sensors = list(cur.fetchall())
        cur.execute(MAPPINGS_SQL)
        mappings = list(cur.fetchall())
        conn.rollback()
    finally:
        conn.close()
    return sensors, mappings


def main(
    environ: Mapping[str, str] | None = None,
    connect: Callable[..., Any] | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    env = os.environ if environ is None else environ
    out, err = out or sys.stdout, err or sys.stderr
    try:
        dsn = env.get("DATABASE_URL", "")
        if not dsn:
            print("keeplist_read: DATABASE_URL is not set", file=err)
            return 2
        if connect is None:
            import psycopg2  # in the monitoring and platform api images; not needed to import this file

            connect = psycopg2.connect
        ref, other = refs(dsn, env.get("SUPABASE_URL"))
        sensors, mappings = read(connect, dsn)
        result = build(sensors, mappings, ref, other)
    except BaseException as exc:  # every error, reported without its text
        print(f"keeplist_read: {describe_error(exc)}", file=err)
        return 1
    out.write(json.dumps(result, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
