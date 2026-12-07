"""Static checks on the SQL in deploy/supabase (never run against a database here).

protects: every file parses as PostgreSQL 17, including the PL/pgSQL in DO blocks; the
          audit previews exactly the rows migration mcp_04 marks; the slugs mcp_01 sets
          are well-formed; every migration says it was not run and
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

pglast = pytest.importorskip("pglast")

ROOT = Path(__file__).resolve().parents[1] / "deploy" / "supabase"
SQL_FILES = sorted(ROOT.rglob("*.sql"))
MIGRATIONS = sorted((ROOT / "migrations").glob("*.sql"))
# The slug format of mcp_01's constraint, and of the slug check PR #52 adds to the MCP server.
SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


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


def _exclusion_rule(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    match = re.search(r"-- exclusion rule:.*?\n(.*?)\n\s*-- end exclusion rule", text, re.S)
    assert match, f"no exclusion rule markers in {path.name}"
    return " ".join(match.group(1).split())  # same rule, whatever the indentation


def test_audit_previews_what_mcp_04_marks() -> None:
    audit = _exclusion_rule(ROOT / "checks" / "051_mcp_data_audit.sql")
    migration = _exclusion_rule(ROOT / "migrations" / "mcp_04_policy_quality.sql")
    assert "requirement_text ~*" in audit
    assert audit == migration


def _marks(requirement_text: str, document_title: str) -> bool:
    """mcp_04's rule in Python: (any of four topic patterns) AND NOT the exception.

    PostgreSQL's \\m and \\M (word start, word end) become lookarounds; ~* is IGNORECASE.
    """
    rule = _exclusion_rule(ROOT / "migrations" / "mcp_04_policy_quality.sql")
    parts = re.findall(r"(requirement_text|document_title) (~\*|!~\*) '([^']*)'", rule)
    assert [(c, op) for c, op, _ in parts] == [
        ("requirement_text", "~*"), ("document_title", "~*"),
        ("requirement_text", "~*"), ("document_title", "~*"),
        ("requirement_text", "!~*"),
    ], "the rule changed shape: update this test"

    def hit(pattern: str, value: str) -> bool:
        py = pattern.replace(r"\m", r"\b(?=\w)").replace(r"\M", r"\b(?<=\w)")
        return re.search(py, value, re.I) is not None

    fields = {"requirement_text": requirement_text, "document_title": document_title}
    topic = any(hit(p, fields[c]) for c, _, p in parts[:4])
    return topic and not hit(parts[4][2], requirement_text)


# The prod rows the audit listed on 2026-12-07 (the readable ones), and what was decided.
@pytest.mark.parametrize(("text", "title", "marked"), [
    ("In 2023 is het Programma Vervanging Lichtmasten opgestart.", "gmb-2024-170067", True),
    ("Ledverlichting heeft een levensduur van 20 jaar.", "gmb-2024-170067", True),
    ("Grafvakken voor algemeen gebruik moeten om de vijftien jaar worden geruimd.", "gmb-2024-170067", True),
    ("Afgesproken is dat tenminste 95% van alle verlichting in Rotterdam moet branden.", "gmb-2024-170067", True),
    ("In het kader van het Besluit op de lijkbezorging hebben gemeenten een toetsende rol in de "
     "ontwatering van begraafplaatsen.", "gmb-2020-65684", True),
    ("Norm 1: Alle energie die nodig is voor de openbare ruimte wordt duurzaam opgewekt in het "
     "plangebied zelf. Denk aan openbare verlichting en gebouwen.", "gmb-2025-138711", True),
    ("De openbare verlichting wordt vleermuisvriendelijk uitgevoerd, zodat foerageer- en vliegroutes "
     "intact blijven.", "gmb-2026-328488", False),
    ("Oude beplanting en bomen op begraafplaatsen zoveel mogelijk behouden.", "gmb-2018-48173", False),
    ("Cultuurhistorische begraafplaatsen inclusief waardevolle bomen behouden.", "gmb-2018-48173", False),
    ("Diervriendelijke verlichting: LED met evenwichtige balans tussen lichtsterkte en verlichtingshoek",
     "gmb-2025-217748", False),
    ("Openbare verlichting is energiezuinig en bij voorkeur diervriendelijk (ecodynamisch)",
     "gmb-2025-138711", False),
    # the verb graven, word boundaries, and a title-only match
    ("Het is verboden zonder vergunning sloten te graven of te dempen.", "Keur", False),
    ("De grafiek toont de fotografie van het turnen.", "Rapport", False),
    ("Een urnenmuur heeft een vergunning nodig.", "Verordening", True),
    ("Een straatboom staat op minimaal 5 meter van een lantaarnpaal.", "Bomenbeleid", False),
    ("Masten worden elke 30 jaar vervangen.", "Beleidsplan openbare verlichting", True),
])
def test_mcp_04_rule_on_prod_rows(text: str, title: str, marked: bool) -> None:
    assert _marks(text, title) is marked


def test_mcp_01_slugs_are_valid_for_the_mcp_server() -> None:
    text = (ROOT / "migrations" / "mcp_01_measure_slugs.sql").read_text(encoding="utf-8")
    slugs = re.findall(r"\('[^']+',\s+'([a-z0-9-]+)'\)", text)
    assert len(slugs) == 14  # the 14 measures issue #51 lists
    assert len(set(slugs)) == 14
    assert all(SLUG_RE.match(s) and len(s) <= 80 for s in slugs)
