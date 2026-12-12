"""Tool parameters as tools/list shows them: description, limits, enums and examples.

The limits are advertised, not enforced, by the schema. If the SDK enforced them it would
answer a violation with pydantic's text, before ``server._run``: no log line, no error
code, no ``fix``. Each tool checks its own arguments instead (``validation.py``,
``tools.py``, ``catalog_tools.py``) and answers with the usual structured error, so the
numbers here must match those checks. tests/mcp_contract/test_schema_contract.py holds
the two together: it calls each tool with every ``examples`` value and with values just
outside every limit.

``limit`` arguments are the one leniency: a limit above its maximum is capped rather than
refused, so the result just holds fewer items than asked for.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from mcp_server.catalog_schemas import ISSUER_LEVELS
from mcp_server.tools import MAX_RADIUS_KM
from mcp_server.validation import (
    CATEGORIES,
    COVERAGE,
    GOALS,
    MAX_KEYWORD_LENGTH,
    MAX_NAME_LENGTH,
    MAX_SLUG_LENGTH,
    POLICY_PROFILES,
)

MAX_LATEST_LIMIT = 500
MAX_HISTORY_LIMIT = 1000
MAX_SEARCH_LIMIT = 50
MAX_RANK_LIMIT = 50
MAX_POLICY_LIMIT = 100
DEFAULT_POLICY_LIMIT = 20


def _param(description: str, *, examples: list[Any] | None = None, **schema: Any) -> Any:
    return Field(description=description, examples=examples, json_schema_extra=schema or None)


def _limit(maximum: int, what: str) -> Any:
    return _param(f"Maximum number of {what}, 1 to {maximum}; a larger value is capped at {maximum}",
                  minimum=1, maximum=maximum)


_S, _N, _W, _E = COVERAGE["sensors"]

Lat = Annotated[float, _param(
    f"Latitude, WGS84 decimal degrees. Data covers the Netherlands (about {_S:g} to {_N:g}); "
    "a point outside it returns outside_coverage",
    examples=[51.92, 52.37], minimum=-90, maximum=90,
)]
Lon = Annotated[float, _param(
    f"Longitude, WGS84 decimal degrees. Data covers the Netherlands (about {_W:g} to {_E:g})",
    examples=[4.47, 4.9], minimum=-180, maximum=180,
)]
RadiusKm = Annotated[float, _param(
    f"Search radius in kilometres, more than 0 and at most {MAX_RADIUS_KM:g}",
    examples=[5, 25], exclusiveMinimum=0, maximum=MAX_RADIUS_KM,
)]
ParameterFilter = Annotated[str | None, _param(
    "Only readings of this parameter: a name or alias from get_parameters. Leave out for all parameters",
    examples=["pm25", "temperature", "no2"],
)]
ParameterName = Annotated[str, _param(
    "Parameter name or alias from get_parameters",
    examples=["temperature", "pm25", "no2"],
)]
LatestLimit = Annotated[int, _limit(MAX_LATEST_LIMIT, "readings")]
HistoryLimit = Annotated[int, _limit(MAX_HISTORY_LIMIT, "readings per station")]
Start = Annotated[str, _param(
    "Start of the time range, ISO 8601; without a timezone it is UTC. The range is at most 30 days",
    examples=["2026-12-01T00:00:00Z"], format="date-time",
)]
End = Annotated[str | None, _param(
    "End of the time range, ISO 8601, after start. Leave out for now",
    examples=["2026-12-02T00:00:00Z"], format="date-time",
)]

Goal = Annotated[str | None, _param(
    "Order by the score for this goal, best first",
    enum=[*GOALS, None],
)]
RankGoal = Annotated[str | None, _param(
    "Give extra weight to this goal",
    enum=[*GOALS, None],
)]
Category = Annotated[str | None, _param(
    "Only measures in this category",
    enum=[*CATEGORIES, None],
)]
Keyword = Annotated[str | None, _param(
    "Words to find in the English name, Dutch name or description, matched literally",
    examples=["dak", "roof"], maxLength=MAX_KEYWORD_LENGTH,
)]
SearchLimit = Annotated[int, _limit(MAX_SEARCH_LIMIT, "measures")]
MeasureRef = Annotated[str, _param(
    "The measure's slug or UUID, from search_bgi_measures (a few measures have no slug and are reached by UUID)",
    examples=["extensive-green-roof", "bioswale-street"], minLength=1, maxLength=MAX_SLUG_LENGTH,
)]
MeasureSlugFilter = Annotated[str | None, _param(
    "Only requirements for this measure (its slug). Leave out for all measures",
    examples=["extensive-green-roof"], maxLength=MAX_SLUG_LENGTH,
)]
MeasureSlugs = Annotated[list[str], _param(
    "2 to 5 different measure slugs (or UUIDs) from search_bgi_measures",
    examples=[["extensive-green-roof", "bioswale-street"]], minItems=2, maxItems=5,
)]
GemeenteCodeOrName = Annotated[str, _param(
    "CBS municipality code or municipality name. A name is matched against the "
    "municipalities that have requirements on record",
    examples=["GM0599", "Rotterdam"], minLength=1, maxLength=MAX_NAME_LENGTH,
)]
GemeenteCode = Annotated[str, _param(
    "CBS municipality code; lookup_municipality finds it from a name",
    examples=["GM0599"], pattern=r"^GM\d{4}$",
)]
PolicyLimit = Annotated[int, _limit(MAX_POLICY_LIMIT, "requirements")]
MunicipalityName = Annotated[str | None, _param(
    "All or part of the municipality's name",
    examples=["Rotter", "'s-Gravenhage"], maxLength=MAX_NAME_LENGTH,
)]
Province = Annotated[str | None, _param(
    "Only municipalities in this province",
    examples=["Zuid-Holland"], maxLength=MAX_NAME_LENGTH,
)]
PolicyProfile = Annotated[str, _param(
    "Weights the goals, costs and maintenance get in the ranking",
    enum=list(POLICY_PROFILES),
)]
RankLimit = Annotated[int, _limit(MAX_RANK_LIMIT, "measures")]

# No examples for the site arguments: test_every_example_works sends one argument at a time
# next to Rotterdam's code, and a lone lat (or a Utrecht point with GM0599) is refused.
_CS, _CN, _CW, _CE = COVERAGE["context"]
SiteLat = Annotated[float | None, _param(
    "Latitude of the site, WGS84, with lon (e.g. 52.0905 for Lombok, Utrecht). The point must lie in the "
    "municipality. The order is then that of the buurt around the point (its heat, flooding, trees and surface); "
    "protected areas and urban form at the point are shown as information only",
    minimum=_CS, maximum=_CN,
)]
SiteLon = Annotated[float | None, _param(
    "Longitude of the site, WGS84, with lat (e.g. 5.096)",
    minimum=_CW, maximum=_CE,
)]
BuurtCode = Annotated[str | None, _param(
    "CBS neighbourhood code (BU + 4 digits of the municipality + 4 characters, e.g. BU03440123) instead of "
    "lat/lon; get_context_summary gives it for a point. The order is then that of this buurt; protected areas "
    "and urban form are checked for the whole buurt, as information only",
    pattern=r"^BU\d{4}[0-9A-Za-z]{4}$",
)]
IssuerLevelFilter = Annotated[str | None, _param(
    "Only rules of this issuer: gemeente (the municipality's own), provincie, waterschap, rijk, or unknown. "
    "Leave out for all",
    enum=[*ISSUER_LEVELS, None],
)]
