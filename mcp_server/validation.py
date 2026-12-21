"""Input checks for every free-text tool argument (MCP release checklist: injection gate).

Rule: a value reaches PostgREST or FROST only after it has been checked against a closed
set (enums), a strict pattern (slugs, CBS codes, UUIDs, municipality names) or, for the
one truly free text (search keyword), quoted so the upstream reads it as a literal.
Error messages echo at most a short, cleaned prefix of what was sent.

Audit (2026-12-07), every string argument and where it goes:

=========================  ================================  ==============================
argument                   upstream                          protection
=========================  ================================  ==============================
keyword                    PostgREST or=(...ilike...)        length cap, double-quoted (2a6eed8)
goal                       none (sorted locally)             enum
category                   PostgREST category=eq.            enum
policy_profile             PostgREST name=eq.                enum
measure_id_or_slug         PostgREST id=eq. / slug=eq.       UUID parse or slug pattern
measure_slug, slugs        PostgREST bgi_measures.slug=eq.   slug pattern
gemeente_code_or_name      PostgREST gemeente_name=ilike.    CBS-code or name pattern
gemeente_code              RPC parameter                     CBS-code pattern
name, province             RPC parameter (SQL ILIKE)         name pattern (no %, _, \\, *)
parameter                  FROST ObservedProperty/name eq    resolved to a canonical name,
                                                             then OData-quoted
start, end                 FROST phenomenonTime              parsed as datetimes, re-formatted
source (from FROST data)   FROST properties/source eq        OData-quoted
=========================  ================================  ==============================
"""

from __future__ import annotations

import json
import re
import unicodedata
import uuid

from mcp.server.mcpserver.exceptions import ToolError

# Goals that carry a score in bgi_measure_scores (production, 2026-12-04).
GOALS = ("flood", "heat", "drought", "biodiversity", "social", "economic")
# As documented in the tool descriptions. Verify against
#   SELECT DISTINCT category FROM bgi_catalog.bgi_measures WHERE status = 'active';
#   SELECT name FROM bgi_catalog.policy_profiles;
# before release (MCP release checklist, open items for Mathis).
# permeable_surfaces (fix 15, owner 2026-12-17): platform migration 088 moves grass pavers,
# permeable parking and permeable paving out of surface_water. Accepted before 088 runs too:
# until then the filter simply finds nothing.
CATEGORIES = ("water_retention", "heat_mitigation", "surface_water", "biodiversity", "permeable_surfaces")
POLICY_PROFILES = ("Balanced", "Flood-focused", "Heat-focused", "Drought-focused",
                   "Biodiversity-first", "Cost-efficient")

MAX_KEYWORD_LENGTH = 100
MAX_NAME_LENGTH = 80
MAX_SLUG_LENGTH = 80

SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
CBS_CODE_RE = re.compile(r"^GM\d{4}$", re.IGNORECASE)
# Letters (any script), digits, spaces and the punctuation real municipality names use:
# 's-Gravenhage, Bergen (NH.), Súdwest-Fryslân, Nuenen, Gerwen en Nederwetten.
# Excludes %, _, *, \ and quotes other than the apostrophe, so a name can never act as
# a LIKE or PostgREST wildcard.
# Search words: letters, digits, spaces and the punctuation that occurs in measure names.
# Everything else is refused here, not by the database: % and _ would be LIKE wildcards
# ("%" returned the whole catalog), and "') OR 1=1--" was refused by Supabase's firewall
# with a 403 instead of by us with a clear error (Iust's test, 2026-12-09).
KEYWORD_RE = re.compile(r"^(?:[^\W_]|[ '\u2019.,()\-/&+])+$")
NAME_RE = re.compile(r"^(?:[^\W_]|[ '\u2019.(),\-/])+$")  # \u2019: typographic apostrophe


def error(code: str, message: str, fix: str, **extra: object) -> ToolError:
    return ToolError(json.dumps({"error": code, "message": message, "fix": fix, "retryable": False, **extra}))


def echo(value: object, limit: int = 60) -> str:
    """A short, printable prefix of a caller's value, for an error message."""
    text = "".join(ch if ch.isprintable() else "?" for ch in str(value))
    return text if len(text) <= limit else text[:limit] + "..."


def _clean(value: str) -> str:
    return unicodedata.normalize("NFC", value).strip()


def check_choice(name: str, value: str | None, choices: tuple[str, ...]) -> str | None:
    """``value`` if it is one of ``choices``; None for none (empty counts as none)."""
    if value is None or not str(value).strip():
        return None
    value = str(value).strip()
    if value not in choices:
        raise error(f"invalid_{name}", f"{name} '{echo(value)}' is not recognized",
                    f"Use one of: {', '.join(choices)}", valid_values=list(choices))
    return value


def check_keyword(keyword: str | None) -> str | None:
    if keyword is None:
        return None
    keyword = _clean(keyword)
    if len(keyword) > MAX_KEYWORD_LENGTH:
        raise error("invalid_keyword", f"keyword is {len(keyword)} characters long",
                    f"Use at most {MAX_KEYWORD_LENGTH} characters")
    if any(not ch.isprintable() for ch in keyword):
        raise error("invalid_keyword", "keyword contains control characters", "Use plain text")
    if keyword and not KEYWORD_RE.match(keyword):
        raise error("invalid_keyword", f"keyword '{echo(keyword)}' contains characters a search cannot use",
                    "Use words: letters, digits, spaces, hyphens and apostrophes (e.g. 'groen dak', 'wadi'); "
                    "wildcards such as % and * are not needed, every keyword matches anywhere in the text")
    return keyword or None


def check_slug(value: str, *, field: str = "measure_slug") -> str | None:
    """The slug, or None when it cannot be a slug (callers report not_found)."""
    value = _clean(value).lower()
    if not value or len(value) > MAX_SLUG_LENGTH or not SLUG_RE.match(value):
        return None
    return value


def measure_ref(value: str) -> tuple[str, str]:
    """("id", uuid) or ("slug", slug) for a measure reference; not_found otherwise."""
    text = _clean(value)
    try:
        return "id", str(uuid.UUID(text))
    except ValueError:
        pass
    slug = check_slug(text)
    if slug is None:
        raise error("measure_not_found", f"'{echo(text)}' is not a measure slug or UUID",
                    "Use search_bgi_measures to find valid slugs (lowercase words joined by '-')")
    return "slug", slug


def check_cbs_code(value: str) -> str:
    code = _clean(value).upper()
    if not CBS_CODE_RE.match(code):
        raise error("invalid_gemeente_code", f"'{echo(value)}' is not a CBS municipality code",
                    "Use a code like GM0599 (Rotterdam); lookup_municipality finds it by name")
    return code


def is_cbs_code(value: str) -> bool:
    return bool(CBS_CODE_RE.match(_clean(value)))


def check_name(field: str, value: str | None) -> str | None:
    """A municipality or province name, or None for none."""
    if value is None:
        return None
    value = _clean(value)
    if not value:
        return None
    if len(value) > MAX_NAME_LENGTH or not NAME_RE.match(value):
        raise error(f"invalid_{field}", f"{field} '{echo(value)}' is not a valid name",
                    f"Use letters, spaces, apostrophes, hyphens and parentheses, at most {MAX_NAME_LENGTH} "
                    "characters (e.g. 'Rotterdam', \"'s-Gravenhage\", 'Zuid-Holland')")
    return value


# -- Coverage ------------------------------------------------------------------------
#
# The data covers the Netherlands. A point elsewhere is a valid coordinate that can only
# ever return nothing, so it gets its own error instead of an empty result: the usual
# cause is lat and lon swapped (Rotterdam as lat=4.47, lon=51.92).

# (south, north, west, east), WGS84 degrees, with a margin of a few km.
COVERAGE: dict[str, tuple[float, float, float, float]] = {
    # Land, plus the Dutch North Sea where KNMI has platform stations.
    "sensors": (50.65, 55.80, 2.50, 7.30),
    # Neighbourhood (CBS buurt) data: land only.
    "context": (50.70, 53.60, 3.30, 7.25),
}


def in_coverage(lat: float, lon: float, area: str = "sensors") -> bool:
    south, north, west, east = COVERAGE[area]
    return south <= lat <= north and west <= lon <= east


def check_coverage(lat: float, lon: float, area: str = "sensors") -> None:
    """outside_coverage for a valid coordinate outside the Netherlands."""
    if in_coverage(lat, lon, area):
        return
    south, north, west, east = COVERAGE[area]
    fix = f"Use a point in the Netherlands: lat {south:g} to {north:g}, lon {west:g} to {east:g}"
    if in_coverage(lon, lat, area):
        fix = f"lat and lon look swapped: try lat={lon}, lon={lat}"
    raise error("outside_coverage",
                f"lat={lat}, lon={lon} is outside the area this server has data for (the Netherlands)",
                fix)
