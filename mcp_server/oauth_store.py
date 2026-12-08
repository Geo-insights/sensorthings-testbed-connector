"""SQLite store of the MCP server's OAuth 2.1 authorization server (#54, part of #50).

What it keeps: registered clients, pending authorization requests (between /authorize and the
consent decision), authorization codes, grants (one per user, client and consent) and their
refresh and access tokens. Codes and tokens are stored as their SHA-256, never as themselves.

Losing the file is harmless: users log in again and clients register again. It lives on the
``mcp_data`` docker volume (``MCP_OAUTH_DB``) so a restart or a new image keeps it.

Every call is a short statement under one lock, so the store can be used from async code
without a thread pool: the database is small and local.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
  client_id TEXT PRIMARY KEY, info TEXT NOT NULL, created_at INTEGER NOT NULL,
  last_used_at INTEGER, registered_ip TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS clients_ip_created ON clients (registered_ip, created_at);
CREATE TABLE IF NOT EXISTS pending (
  id_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, params TEXT NOT NULL, expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS grants (
  grant_id TEXT PRIMARY KEY, client_id TEXT NOT NULL, subject TEXT NOT NULL,
  created_at INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS codes (
  code_hash TEXT PRIMARY KEY, grant_id TEXT NOT NULL, data TEXT NOT NULL,
  expires_at INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS refresh_tokens (
  token_hash TEXT PRIMARY KEY, grant_id TEXT NOT NULL, data TEXT NOT NULL,
  expires_at INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS refresh_grant ON refresh_tokens (grant_id);
CREATE TABLE IF NOT EXISTS access_tokens (
  token_hash TEXT PRIMARY KEY, grant_id TEXT NOT NULL, data TEXT NOT NULL, expires_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS access_grant ON access_tokens (grant_id);
"""


def digest(secret: str) -> str:
    """What the store keeps instead of a code or token."""
    return hashlib.sha256(secret.encode()).hexdigest()


@dataclass(frozen=True)
class StoredSecret:
    """A code, refresh token or access token as the store returns it."""

    grant_id: str
    data: str
    expires_at: int
    used: bool
    grant_active: bool


class OAuthStore:
    def __init__(self, path: str, *, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._clock = clock

    @property
    def _db(self) -> sqlite3.Connection:
        """The connection, opened on first use: building the app touches no disk."""
        with self._lock:
            if self._conn is None:
                if self.path != ":memory:":
                    os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
                conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
                conn.execute("PRAGMA journal_mode=WAL" if self.path != ":memory:" else "PRAGMA journal_mode=MEMORY")
                conn.executescript(SCHEMA)
                self._conn = conn
            return self._conn

    def now(self) -> int:
        return int(self._clock())

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # -- clients ---------------------------------------------------------------------

    def add_client(self, client_id: str, info: str, ip: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO clients (client_id, info, created_at, registered_ip) VALUES (?, ?, ?, ?)",
                (client_id, info, self.now(), ip))

    def get_client(self, client_id: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT info FROM clients WHERE client_id = ?", (client_id,)).fetchone()
        return str(row[0]) if row else None

    def touch_client(self, client_id: str) -> None:
        with self._lock:
            self._db.execute("UPDATE clients SET last_used_at = ? WHERE client_id = ?", (self.now(), client_id))

    def count_clients(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT count(*) FROM clients").fetchone()[0])

    def count_registrations(self, ip: str, since: int) -> int:
        with self._lock:
            return int(self._db.execute(
                "SELECT count(*) FROM clients WHERE registered_ip = ? AND created_at >= ?", (ip, since)).fetchone()[0])

    # -- pending authorization requests --------------------------------------------

    def add_pending(self, request_id: str, client_id: str, params: str, ttl: int) -> None:
        with self._lock:
            self._db.execute("INSERT INTO pending VALUES (?, ?, ?, ?)",
                             (digest(request_id), client_id, params, self.now() + ttl))

    def get_pending(self, request_id: str) -> tuple[str, str] | None:
        """(client_id, params) of a request that has not expired."""
        with self._lock:
            row = self._db.execute("SELECT client_id, params FROM pending WHERE id_hash = ? AND expires_at > ?",
                                   (digest(request_id), self.now())).fetchone()
        return (str(row[0]), str(row[1])) if row else None

    def take_pending(self, request_id: str) -> tuple[str, str] | None:
        """Like ``get_pending``, and deletes it: a request is decided once."""
        with self._lock:
            row = self._db.execute("DELETE FROM pending WHERE id_hash = ? RETURNING client_id, params, expires_at",
                                   (digest(request_id),)).fetchone()
        if not row or int(row[2]) <= self.now():
            return None
        return str(row[0]), str(row[1])

    # -- grants ------------------------------------------------------------------------

    def add_grant(self, grant_id: str, client_id: str, subject: str) -> None:
        with self._lock:
            self._db.execute("INSERT INTO grants (grant_id, client_id, subject, created_at) VALUES (?, ?, ?, ?)",
                             (grant_id, client_id, subject, self.now()))

    def revoke_grant(self, grant_id: str) -> None:
        """Ends a grant: every code and token of it stops working at once."""
        with self._lock:
            self._db.execute("UPDATE grants SET revoked = 1 WHERE grant_id = ?", (grant_id,))
            self._db.execute("DELETE FROM access_tokens WHERE grant_id = ?", (grant_id,))
            self._db.execute("DELETE FROM refresh_tokens WHERE grant_id = ?", (grant_id,))

    # -- codes and tokens -------------------------------------------------------------

    _TABLES: ClassVar[dict[str, tuple[str, str]]] = {"code": ("codes", "code_hash"), "refresh": ("refresh_tokens", "token_hash"),
               "access": ("access_tokens", "token_hash")}

    def add_secret(self, kind: str, secret: str, grant_id: str, data: str, ttl: int) -> None:
        table, key = self._TABLES[kind]
        with self._lock:
            self._db.execute(f"INSERT INTO {table} ({key}, grant_id, data, expires_at) VALUES (?, ?, ?, ?)",
                             (digest(secret), grant_id, data, self.now() + ttl))

    def get_secret(self, kind: str, secret: str) -> StoredSecret | None:
        table, key = self._TABLES[kind]
        used = "s.used" if kind != "access" else "0"
        with self._lock:
            row = self._db.execute(
                f"SELECT s.grant_id, s.data, s.expires_at, {used}, coalesce(g.revoked, 1) "
                f"FROM {table} s LEFT JOIN grants g ON g.grant_id = s.grant_id WHERE s.{key} = ?",
                (digest(secret),)).fetchone()
        if not row:
            return None
        return StoredSecret(grant_id=str(row[0]), data=str(row[1]), expires_at=int(row[2]),
                            used=bool(row[3]), grant_active=not bool(row[4]))

    def mark_used(self, kind: str, secret: str) -> bool:
        """Marks a code or refresh token used. False when it already was (a replay)."""
        table, key = self._TABLES[kind]
        with self._lock:
            cur = self._db.execute(f"UPDATE {table} SET used = 1 WHERE {key} = ? AND used = 0",
                                   (digest(secret),))
        return cur.rowcount == 1

    # -- housekeeping ---------------------------------------------------------------

    def purge(self, *, unused_client_days: int = 7, idle_client_days: int = 90) -> None:
        """Deletes what has expired, and clients nobody uses."""
        now = self.now()
        day = 86_400
        with self._lock:
            self._db.execute("DELETE FROM pending WHERE expires_at <= ?", (now,))
            self._db.execute("DELETE FROM codes WHERE expires_at <= ?", (now,))
            self._db.execute("DELETE FROM access_tokens WHERE expires_at <= ?", (now,))
            self._db.execute("DELETE FROM refresh_tokens WHERE expires_at <= ?", (now,))
            # A grant with no refresh token left can never give out a token again.
            self._db.execute("DELETE FROM grants WHERE grant_id NOT IN (SELECT grant_id FROM refresh_tokens) "
                             "AND grant_id NOT IN (SELECT grant_id FROM codes) AND created_at <= ?", (now - day,))
            self._db.execute("DELETE FROM clients WHERE last_used_at IS NULL AND created_at <= ?",
                             (now - unused_client_days * day,))
            self._db.execute("DELETE FROM clients WHERE last_used_at IS NOT NULL AND last_used_at <= ?",
                             (now - idle_client_days * day,))
