"""Static checks on the SQL in deploy/supabase (never run against a database here).

protects: every file parses as PostgreSQL 17, including the PL/pgSQL in DO blocks; the
          audit previews exactly the rows migration mcp_04 marks; the slugs mcp_01 sets
          pass the MCP server's own slug check; every migration says it was not run and
          wraps its changes in a transaction
fails_when: a typo in a migration, the audit and the migration drift apart, a slug the
            MCP server would refuse
no_claim: that the tables and columns exist (each migration checks that itself, at the
          start, and stops if not); behaviour on real data
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from mcp_server.validation import SLUG_RE

pglast = pytest.importorskip("pglast")

ROOT = Path(__file__).resolve().parents[1] / "deploy" / "supabase"
SQL_FILES = sorted(ROOT.rglob("*.sql"))
MIGRATIONS = sorted((ROOT / "migrations").glob("*.sql"))


@pytest.mark.parametrize("path", SQL_FILES, ids=lambda p: p.name)
def test_sql_parses(path: Path) -> None:
    from pglast.ast import DoStmt

    for raw in pglast.parse_sql(path.read_text(encoding="utf-8")):
        if isinstance(raw.stmt, DoStmt):
            body = next(a.arg.sval for a in raw.stmt.args if a.defname == "as")
            pglast.parse_plpgsql(f"CREATE FUNCTION f() RETURNS void LANGUAGE plpgsql AS $x${body}$x$;")


@pytest.mark.parametrize("path", MIGRATIONS, ids=lambda p: p.name)
def test_migrations_are_marked_and_transactional(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert "NOT RUN" in text.split("\n\n")[0] + text[:1500]
    assert re.search(r"^BEGIN;$", text, re.M) and re.search(r"^COMMIT;$", text, re.M)


def test_audit_previews_what_mcp_04_marks() -> None:
    pattern = re.compile(r"requirement_text ~\* '([^']+)'")
    audit = pattern.findall((ROOT / "checks" / "051_mcp_data_audit.sql").read_text(encoding="utf-8"))
    migration = pattern.findall((ROOT / "migrations" / "mcp_04_policy_quality.sql").read_text(encoding="utf-8"))
    assert audit and audit == migration


def test_mcp_01_slugs_are_valid_for_the_mcp_server() -> None:
    text = (ROOT / "migrations" / "mcp_01_measure_slugs.sql").read_text(encoding="utf-8")
    slugs = re.findall(r"\('[^']+',\s+'([a-z0-9-]+)'\)", text)
    assert len(slugs) == 14  # the 14 measures issue #51 lists
    assert len(set(slugs)) == 14
    assert all(SLUG_RE.match(s) and len(s) <= 80 for s in slugs)
