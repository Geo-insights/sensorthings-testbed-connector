"""MCP tool implementations for BGI catalog, policy, ranking, and geography.

Each tool queries Supabase via PostgREST and returns structured results.
"""

from __future__ import annotations

import datetime
import logging
import re
from collections.abc import Iterable, Mapping
from typing import Any, Literal, cast

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from mcp_server import place_need, ranking
from mcp_server.catalog_schemas import (
    APPLIES_TO,
    ISSUER_LEVELS,
    AppliesTo,
    CoBenefit,
    CompareResult,
    ComparisonEntry,
    Constraint,
    ContextSummary,
    Contribution,
    CostEntry,
    CriterionNeed,
    CriterionWeight,
    GoalScore,
    InsufficientMeasure,
    IssuerLevel,
    MeasureDetail,
    MeasureSummary,
    MunicipalityInfo,
    MunicipalityResult,
    PlaceAdjustment,
    PlaceIndicator,
    PlaceUsed,
    PolicyRequirement,
    PolicyResult,
    RankContext,
    RankCost,
    RankedMeasure,
    RankResult,
    SearchMeasuresResult,
    SiteConstraint,
    SiteDetail,
    SiteLayerStatus,
    SiteRequirements,
    UnitPrice,
)
from mcp_server.performance import performance_params, range_text
from mcp_server.supabase_client import SupabaseCircuitOpen, SupabaseReadClient
from mcp_server.validation import (
    CATEGORIES,
    GOALS,
    MAX_KEYWORD_LENGTH,
    POLICY_PROFILES,
    check_cbs_code,
    check_choice,
    check_coverage,
    check_keyword,
    check_name,
    check_slug,
    echo,
    is_cbs_code,
    measure_ref,
)

logger = logging.getLogger(__name__)


def _latest(values: Iterable[Any]) -> str | None:
    """The newest of ``values`` (ISO 8601 strings as PostgREST returns them), as ISO 8601.

    ``last_updated`` of a tool answer is the newest change among the catalog rows behind
    it, so a client can say how current the answer is. None when no row has a date."""
    best: datetime.datetime | None = None
    for value in values:
        if not isinstance(value, str) or not value:
            continue
        try:
            moment = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=datetime.UTC)
        if best is None or moment > best:
            best = moment
    return best.isoformat() if best else None


def _error_json(error: str, message: str, fix: str) -> str:
    import json
    return json.dumps({"error": error, "message": message, "fix": fix, "retryable": False})


VALID_GOALS = GOALS
__all__ = ["MAX_KEYWORD_LENGTH", "VALID_GOALS"]
_ALL_ACTIVE = "100"  # the catalog holds 44 active measures


def _check_goal(goal: str | None) -> str | None:
    """The goal, or None for no goal (an empty string counts as none)."""
    return check_choice("goal", goal, GOALS)


def _check_limit(limit: int, maximum: int) -> int:
    """Reject a limit below 1; cap one above the documented maximum."""
    if limit < 1:
        raise ToolError(_error_json(
            "invalid_limit",
            f"limit={limit} must be at least 1",
            f"Use a limit between 1 and {maximum}",
        ))
    return min(limit, maximum)


def _pgrst_quoted(value: str) -> str:
    """A value for a PostgREST logic tree (``or=(...)``), quoted so it stays one value.

    Inside ``or=(a.ilike.x,b.ilike.y)`` a comma, a dot or a parenthesis in an
    unquoted value is syntax: ``keyword="x,slug.neq.y"`` used to add the caller's own
    condition to the query. In double quotes those characters are literal; a double
    quote or backslash inside is escaped with a backslash (PostgREST's rule).
    """
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


_POLICY_ROW_CAP = 1000  # policy rows read per municipality (Rotterdam has ~100)


async def _municipality_name(client: SupabaseReadClient, code: str) -> str | None:
    try:
        rows = await _find_municipalities(client, code=code, limit=1)
    except ToolError:
        return None
    return rows[0].get("name") if rows else None


# -- Tier 1 ----------------------------------------------------------------


async def search_bgi_measures(
    client: SupabaseReadClient,
    goal: str | None = None,
    category: str | None = None,
    keyword: str | None = None,
    limit: int = 20,
) -> SearchMeasuresResult:
    """Search/filter the BGI measure catalog."""
    limit = _check_limit(limit, 50)
    goal = _check_goal(goal)

    # Build PostgREST query params. With a goal the order is the goal score, which
    # PostgREST cannot sort the parent rows by, so every match is fetched and the
    # limit applied after sorting (the limit used to cut by completeness first, so
    # the best scorers for the goal could be missing altogether).
    params: dict[str, str] = {
        "select": "id,name,name_nl,slug,category,scale,maintenance_level,"
                  "data_completeness,updated_at,"
                  "bgi_measure_scores(goal,score,confidence)",
        "status": "eq.active",
        "limit": _ALL_ACTIVE if goal else str(limit),
        # A tie-break and an ordered embed, so equal completeness (and the goal_scores
        # list inside each measure) come back the same way on every call.
        "order": "data_completeness.desc.nullslast,slug.asc.nullslast,id.asc",
        "bgi_measure_scores.order": "goal.asc",
    }

    category = check_choice("category", category, CATEGORIES)
    if category:
        params["category"] = f"eq.{category}"

    keyword = check_keyword(keyword)
    if keyword:
        pattern = _pgrst_quoted(f"*{keyword}*")
        params["or"] = (
            f"(name.ilike.{pattern},"
            f"name_nl.ilike.{pattern},"
            f"description.ilike.{pattern})"
        )

    rows = await client.get("bgi_measures", params=params)

    measures: list[MeasureSummary] = []
    for row in rows:
        scores = [
            GoalScore(goal=s["goal"], score=s["score"], confidence=s.get("confidence"))
            for s in row.get("bgi_measure_scores", [])
        ]
        measures.append(MeasureSummary(
            id=row["id"],
            name=row["name"],
            name_nl=row.get("name_nl"),
            slug=row.get("slug"),
            category=row["category"],
            scale=row.get("scale"),
            maintenance_level=row.get("maintenance_level"),
            data_completeness=row.get("data_completeness"),
            goal_scores=scores,
            updated_at=row.get("updated_at"),
        ))

    # Sort by goal score if a goal filter is specified; a measure without a score
    # for that goal sorts last. Stable sort keeps completeness order among equals.
    if goal and measures:
        measures.sort(
            key=lambda m: next(
                (s.score for s in m.goal_scores if s.goal == goal), -1
            ),
            reverse=True,
        )
        measures = measures[:limit]

    return SearchMeasuresResult(
        measures=measures,
        count=len(measures),
        last_updated=_latest(m.updated_at for m in measures),
    )


async def get_measure_detail(
    client: SupabaseReadClient,
    measure_id_or_slug: str,
) -> MeasureDetail:
    """Full detail for one BGI measure."""
    return (await _measure_detail(client, measure_id_or_slug))[0]


async def _measure_detail(
    client: SupabaseReadClient,
    measure_id_or_slug: str,
) -> tuple[MeasureDetail, dict[str, Any]]:
    """The detail and the raw bgi_measures row (compare_measures reads its price estimate)."""
    # A UUID or a slug, checked: anything else is not_found before any query (a
    # 36-character non-UUID used to reach PostgREST as id=eq.<text> and come back as a
    # server fault).
    filter_key, ref = measure_ref(measure_id_or_slug)
    filter_val = f"eq.{ref}"

    params = {
        "select": "*,bgi_measure_scores(goal,score,confidence,updated_at)",
        "bgi_measure_scores.order": "goal.asc",
        filter_key: filter_val,
        "status": "eq.active",
        "limit": "1",
    }
    rows = await client.get("bgi_measures", params=params)
    if not rows:
        raise ToolError(_error_json(
            "measure_not_found",
            f"No active measure found with {filter_key}='{ref}'",
            "Use search_bgi_measures to find valid measure names and slugs",
        ))

    measure = rows[0]
    measure_id = measure["id"]

    # Fetch related data in parallel-ish (sequential for simplicity)
    # Every list has an explicit order: without one PostgREST returns rows in whatever
    # order the table holds them, and a measure with two rows for one fact (several do)
    # could answer differently from one call to the next.
    perf_rows = await client.get("measure_performance", params={
        "measure_id": f"eq.{measure_id}",
        "select": "id,parameter_key,value_typical,value_min,value_max,confidence,conditions,methodology,"
                  "evidence_id,created_at,updated_at,parameter_units(unit_symbol,display_name),measure_evidence(title,country)",
        "order": "parameter_key.asc,value_typical.asc.nullslast,id.asc",
    })
    cost_rows = await client.get("measure_costs", params={
        "measure_id": f"eq.{measure_id}",
        "select": "cost_type,value_typical,value_low,value_high,unit_basis,currency,price_year,region,"
                  "confidence,evidence_id,updated_at",
        "order": "cost_type.asc,unit_basis.asc,price_year.desc.nullslast,value_typical.asc.nullslast",
    })
    co_benefit_rows = await client.get("measure_co_benefits", params={
        "measure_id": f"eq.{measure_id}",
        "select": "benefit_category,impact_level,description",
        "order": "benefit_category.asc",
    })
    constraint_rows = await client.get("measure_constraints", params={
        "measure_id": f"eq.{measure_id}",
        "select": "constraint_type_code,compatibility,penalty_factor,explanation",
        "order": "constraint_type_code.asc",
    })
    site_req_rows = await client.get("measure_site_requirements", params={
        "measure_id": f"eq.{measure_id}",
        "select": "min_area_m2,max_slope_pct,suitable_soil_types,"
                  "max_groundwater_depth_m,requires_structural_check,"
                  "min_sun_hours_day,shade_tolerance",
    })

    scores = [
        GoalScore(goal=s["goal"], score=s["score"], confidence=s.get("confidence"))
        for s in measure.get("bgi_measure_scores", [])
    ]

    costs = [
        CostEntry(
            cost_type=c["cost_type"],
            value_typical=c.get("value_typical"),
            value_low=c.get("value_low"),
            value_high=c.get("value_high"),
            unit_basis=c.get("unit_basis") or "per_m2",
            currency=c.get("currency") or "EUR",
            price_year=c.get("price_year"),
            region=c.get("region"),
            confidence=c.get("confidence"),
        )
        for c in cost_rows
    ]

    co_benefits = [
        CoBenefit(
            benefit_category=cb["benefit_category"],
            impact_level=cb["impact_level"],
            description=cb.get("description"),
        )
        for cb in co_benefit_rows
    ]

    constraints = [
        Constraint(
            constraint_type_code=cn["constraint_type_code"],
            compatibility=cn["compatibility"],
            penalty_factor=cn.get("penalty_factor"),
            explanation=cn.get("explanation"),
        )
        for cn in constraint_rows
    ]

    site_reqs = None
    if site_req_rows:
        sr = site_req_rows[0]
        site_reqs = SiteRequirements(
            min_area_m2=sr.get("min_area_m2"),
            max_slope_pct=sr.get("max_slope_pct"),
            suitable_soil_types=sr.get("suitable_soil_types"),
            max_groundwater_depth_m=sr.get("max_groundwater_depth_m"),
            requires_structural_check=sr.get("requires_structural_check", False),
            min_sun_hours_day=sr.get("min_sun_hours_day"),
            shade_tolerance=sr.get("shade_tolerance"),
        )

    detail = MeasureDetail(
        id=measure["id"],
        name=measure["name"],
        name_nl=measure.get("name_nl"),
        slug=measure.get("slug"),
        category=measure["category"],
        description=measure.get("description"),
        scale=measure.get("scale"),
        geometry_type=measure.get("geometry_type"),
        maintenance_level=measure.get("maintenance_level"),
        typical_lifespan_years=measure.get("typical_lifespan_years"),
        implementation_complexity=measure.get("implementation_complexity"),
        data_completeness=measure.get("data_completeness"),
        wb_nbs_family=measure.get("wb_nbs_family"),
        goal_scores=scores,
        performance=performance_params(perf_rows),
        costs=costs,
        co_benefits=co_benefits,
        constraints=constraints,
        site_requirements=site_reqs,
        unit_prices=[UnitPrice(label=p.label, capex=p.capex, opex=p.opex)
                     for p in ranking.unit_prices(measure.get("geometry_template"))],
        evidence_count=len({r["evidence_id"] for r in (*perf_rows, *cost_rows) if r.get("evidence_id")}),
        last_updated=_latest([
            measure.get("updated_at"),
            *((s or {}).get("updated_at") for s in measure.get("bgi_measure_scores") or []),
            *(p.get("updated_at") for p in perf_rows),
            *(c.get("updated_at") for c in cost_rows),
        ]),
    )
    return detail, measure


# The publication type in an official document identifier (zoek.officielebekendmakingen.nl)
# names who issued it: Gemeenteblad, Provinciaal blad, Waterschapsblad, Staatscourant. Utrecht's
# answer used to show a provincial budget line (prb-2025-19188) as one of the city's own rules.
_ISSUER_BY_PREFIX: dict[str, IssuerLevel] = {
    "gmb": "gemeente", "prb": "provincie", "wsb": "waterschap", "stcrt": "rijk",
}
_IDENTIFIER_RE = re.compile(r"^(gmb|prb|wsb|stcrt)-\d{4}-\d+", re.IGNORECASE)
_SOURCE_URL_RE = re.compile(r"/(gmb|prb|wsb|stcrt)-\d{4}-\d+", re.IGNORECASE)
_ISSUER_ORDER = {level: i for i, level in enumerate(ISSUER_LEVELS)}


def issuer_level(document_identifier: Any, source_url: Any) -> IssuerLevel:
    """Who issued a rule, from the document identifier, else the source URL; unknown if neither says."""
    for value, pattern in ((document_identifier, _IDENTIFIER_RE), (source_url, _SOURCE_URL_RE)):
        match = pattern.search(value.strip()) if isinstance(value, str) else None
        if match:
            return _ISSUER_BY_PREFIX[match.group(1).lower()]
    return "unknown"


def row_issuer_level(row: Mapping[str, Any]) -> IssuerLevel:
    """A policy row's issuer: its own issuer_level column when that holds a known level
    (measure_miner#36 set it from the document identifier on 2026-12-11), else issuer_level()
    on the identifier and URL, for rows without the column or with it empty."""
    stored = row.get("issuer_level")
    # "unknown" in the column says no more than an empty column: the identifier and URL decide.
    if isinstance(stored, str) and stored in ISSUER_LEVELS and stored != "unknown":
        return cast("IssuerLevel", stored)
    return issuer_level(row.get("document_identifier"), row.get("source_url"))


def _applies_to(row: Mapping[str, Any]) -> AppliesTo | None:
    """What the rule is about, as reviewed; None when it was not (or the column is not there yet)."""
    stored = row.get("applies_to")
    return cast("AppliesTo", stored) if isinstance(stored, str) and stored in APPLIES_TO else None


def _date(value: object) -> datetime.date | None:
    """A date column (2026-12-31, or a timestamp that starts with one); None when empty or unreadable."""
    if not value:
        return None
    try:
        return datetime.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _validity(valid_until: str | None, today: datetime.date) -> Literal["valid", "expired", "unknown"]:
    end = _date(valid_until)
    if end is None:
        return "unknown"
    return "valid" if end >= today else "expired"


def _text(value: object) -> str | None:
    """A text column on one line; None when empty."""
    return (" ".join(str(value).split()) or None) if value else None


def _probably_expired_warning(probably_ended_from: object, source: object, today: datetime.date) -> str | None:
    """Why a rule without an end date is probably expired: its own evidence (the period in the title
    of its regulation has passed), set by the policy scope review (measure_miner reports/policy_scope)
    only where no end date could be proven. None until that day comes."""
    start = _date(probably_ended_from)
    if start is None or start > today:
        return None
    evidence = _text(source) or "no evidence recorded"
    return (f"Probably expired since {start.isoformat()} ({evidence}). No end date is on record, so validity "
            "stays unknown; check the source before presenting it as open.")


# The publication number in an official URL (gmb-2024-170067): one document, whatever the title or
# URL form (.html, .pdf) of a row.
_PUBLICATION_RE = re.compile(r"/((?:gmb|prb|wsb|stcrt)-\d{4}-\d+)(?!\d)", re.IGNORECASE)


def _document_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """One published document: its publication number when the URL holds one, else the title,
    date and URL that also group a rule's rows."""
    url = row.get("source_url")
    match = _PUBLICATION_RE.search(url) if isinstance(url, str) else None
    if match:
        return ("publication", match.group(1).lower())
    return row.get("document_title"), row.get("document_date"), url


# Columns of the expired-rules read: only what the warning names, and where the end comes from.
_EXPIRED_SELECT = "requirement_text,document_title,document_date,source_url,valid_until"
_WARNING_QUOTE_CHARS = 120

# validity_source of an end that holds for one rule only: a later version of the regulation no
# longer has the rule's text, while the regulation itself goes on (measure_miner
# computation/policy_validity.py, rule_end; its test pins this wording). Such an end says nothing
# about the document's other rules, so it never makes them possibly expired.
RULE_ONLY_END = "tekst niet meer in "


def _ends_the_document(row: Mapping[str, Any]) -> bool:
    """Whether an expired rule says something about its document's other rules."""
    return not str(row.get("validity_source") or "").startswith(RULE_ONLY_END)


async def _expired_by_document(
    client: SupabaseReadClient, gemeente_code: str, today: datetime.date, *, with_source: bool,
) -> dict[tuple[Any, ...], list[Mapping[str, Any]]] | None:
    """Every expired rule of the municipality, per document, whatever measure or issuer it has.

    A read of its own: the main read may be narrowed to one measure (!inner), one issuer or the
    row cap, and the expired rule of a document (a 2021/2022 subsidy ceiling) is often linked to
    no measure or another one. None when the read fails (e.g. before mcp_04 adds valid_until):
    the answer then says its rules were not checked. with_source: the table has validity_source
    (the main read, select *, shows it); before the scope review adds it there are no rule-only ends.
    """
    params = {
        "select": _EXPIRED_SELECT + (",validity_source" if with_source else ""),
        "gemeente_code": f"eq.{gemeente_code}",
        "valid_until": f"lt.{today.isoformat()}",
        "order": "valid_until.desc",
        "limit": str(_POLICY_ROW_CAP),
    }
    if with_source:
        # Rule-only ends are left out by the database too, so they do not use up the row cap.
        params["or"] = f'(validity_source.is.null,validity_source.not.like."{RULE_ONLY_END}*")'
    try:
        rows = await client.get("measure_policy_context", params=params)
    except (httpx.HTTPError, SupabaseCircuitOpen) as exc:
        logger.warning("get_policy_requirements: expired-rules read failed for %s: %s",
                       gemeente_code, type(exc).__name__)
        return None
    by_document: dict[tuple[Any, ...], list[Mapping[str, Any]]] = {}
    for r in rows or []:
        # The filter is re-checked here: a rule counts only if it has really expired, and only
        # when its end is not one of that rule alone.
        if _validity(r.get("valid_until"), today) == "expired" and _ends_the_document(r):
            by_document.setdefault(_document_key(r), []).append(r)
    return by_document


def _possibly_expired_warning(expired: list[Mapping[str, Any]]) -> str:
    """Why a rule without an end date is possibly expired: the latest-ending expired rule of its document."""
    last = max(expired, key=lambda r: str(r.get("valid_until") or ""))
    text = " ".join(str(last.get("requirement_text") or "").split())
    if len(text) > _WARNING_QUOTE_CHARS:
        text = text[:_WARNING_QUOTE_CHARS - 1].rstrip() + "…"
    others = f" (and {len(expired) - 1} other expired rule(s))" if len(expired) > 1 else ""
    return (f"Possibly expired: another rule of the same document expired on {str(last['valid_until'])[:10]}: "
            f"\"{text}\"{others}. This rule has no end date of its own, so its validity stays unknown; "
            "check the source before presenting it as open.")


VALIDITY_NOT_CHECKED = (
    "Validity not checked: the expired rules of this municipality could not be read just now, so a rule "
    "with validity unknown and no validity_warning may belong to a document whose other rules have "
    "expired (it would carry validity_warning). Do not present any of them as open; check the source.")


def _currency_band(q: PolicyRequirement) -> int:
    """Where a rule goes within its issuer: valid, unknown, probably/possibly expired, expired.

    Rotterdam (2026-12-26) listed its 2020 and 2021 subsidy rules, all expired, before its 2024
    ones (no end date): incentive sorts before mandate, so the limit of 20 held only expired rules.
    """
    if q.validity == "valid":
        return 0
    if q.validity == "expired":
        return 3
    return 2 if q.validity_warning else 1


# Where a rule goes within its issuer and validity band (owner, 2026-12-26): rules about measures
# first, then conditions of a scheme or a kind of project, then rules not reviewed yet, and rules
# about something that is no measure last. Rotterdam's 9 current rules (gmb-2024-170067) held 8
# about other things (maintenance standards, budgets) ahead of its one rule about a measure.
# Not reviewed (None) goes before other_activity: on production (2026-12-26) the 12,037 rules
# without applies_to are nearly all in municipalities not reviewed yet, and of the 2,059 reviewed
# rules 78% concern measures (measures, whole_scheme, project_type). No municipality has both
# rules without applies_to and other_activity rules, so this choice changes no answer today.
_APPLIES_TO_ORDER: dict[AppliesTo | None, int] = {
    "measures": 0, "whole_scheme": 1, "project_type": 1, None: 2, "other_activity": 3,
}


async def get_policy_requirements(
    client: SupabaseReadClient,
    gemeente_code_or_name: str,
    measure_slug: str | None = None,
    limit: int = 20,
    issuer: str | None = None,
) -> PolicyResult:
    """Per-municipality regulatory requirements from Officiele Bekendmakingen."""
    limit = _check_limit(limit, 100)
    level = cast("IssuerLevel | None", check_choice("issuer_level", issuer, ISSUER_LEVELS))
    # Resolve name to code if needed
    raw = gemeente_code_or_name.strip()
    if not raw:
        raise ToolError(_error_json(
            "invalid_municipality",
            "gemeente_code_or_name is empty",
            "Give a CBS code such as GM0599 or a municipality name such as Rotterdam",
        ))
    if is_cbs_code(raw):
        gemeente_code = check_cbs_code(raw)
        gemeente_name = gemeente_code
    else:
        query = check_name("municipality", raw) or raw
        # Name lookup in the policy rows themselves. geo_context.municipalities is
        # not exposed over the REST API (only bgi_catalog is: PGRST106), and a
        # municipality without policy rows has nothing to return anyway. An exact
        # name wins over a partial match ("Den Haag" vs "Den Helder").
        name_rows = await client.get("measure_policy_context", params={
            "select": "gemeente_code,gemeente_name",
            "gemeente_name": f"ilike.*{query}*",
            "gemeente_code": "not.is.null",
            "limit": "200",
        })
        if not name_rows:
            raise ToolError(_error_json(
                "municipality_not_found",
                f"No policy requirements on record for a municipality matching '{query}'",
                "Check the spelling, or pass the CBS code (e.g. GM0599); "
                "municipalities without published requirements return nothing",
            ))
        exact = [r for r in name_rows if (r.get("gemeente_name") or "").casefold() == query.casefold()]
        best = (exact or name_rows)[0]
        gemeente_code = best["gemeente_code"]
        gemeente_name = best.get("gemeente_name") or query

    # "*": columns added later (valid_until, from deploy/supabase/migrations/mcp_04) show up
    # without a code change, and the query keeps working before that migration runs.
    # Rows marked excluded never reach us: RLS hides them from anon (mcp_05).
    params: dict[str, str] = {
        "select": "*,bgi_measures(name,slug)",
        "gemeente_code": f"eq.{gemeente_code}",
        # Not by valid_until (checked on production 2026-12-26): nulls first would cut Eindhoven's
        # 10 valid rows behind its 4,374 without an end date, nulls last would read GM1724's 1,208
        # expired rows before its 435 without one. Current rules go first after the read (below).
        "order": "requirement_type,document_date.desc",
        # One rule comes back once per linked measure, so limit counts requirements after
        # grouping (below), not rows: count and truncated used to disagree (19, truncated).
        "limit": str(_POLICY_ROW_CAP + 1),
    }

    slug: str | None = None
    if measure_slug and measure_slug.strip():
        slug = check_slug(measure_slug)
        if slug is None:
            raise ToolError(_error_json(
                "measure_not_found",
                f"'{echo(measure_slug)}' is not a measure slug",
                "Use search_bgi_measures to find valid slugs",
            ))
        # Only requirements linked to this measure: the embed must exist (!inner), else
        # PostgREST returns every row with bgi_measures set to null.
        params["select"] = params["select"].replace("bgi_measures(name,slug)", "bgi_measures!inner(name,slug)")
        params["bgi_measures.slug"] = f"eq.{slug}"

    prefix = next((p for p, lvl in _ISSUER_BY_PREFIX.items() if lvl == level), None)
    if prefix is not None:
        # Narrow the read to that issuer's documents, so the row cap is spent on them (Eindhoven
        # has 4,000+ rows); the exact test is row_issuer_level() below. The row's own column
        # comes first, the prefixes keep rows whose column is empty (an eq filter alone would
        # drop them). "unknown" has no prefix to filter on and is filtered after the read.
        params["or"] = (f"(issuer_level.eq.{level},document_identifier.like.{prefix}-*,"
                        f"source_url.like.*/{prefix}-*)")

    rows = await client.get("measure_policy_context", params=params)
    rows_cut = len(rows) > _POLICY_ROW_CAP
    rows = rows[:_POLICY_ROW_CAP]
    if gemeente_name == gemeente_code:  # called with a code: give the name too
        gemeente_name = next((r["gemeente_name"] for r in rows if r.get("gemeente_name")), None)             or await _municipality_name(client, gemeente_code) or gemeente_code

    # One rule linked to several measures comes back once per measure: show it once,
    # with every measure it covers (issue #51).
    today = datetime.date.today()
    grouped: dict[tuple[Any, ...], PolicyRequirement] = {}
    for r in rows:
        applies_to = _applies_to(r)
        # A rule about something that is no measure (e.g. a green fence) keeps a link in the
        # table, because a rule exists only through its links; it is never shown as a measure's rule.
        if applies_to == "other_activity" and slug is not None:
            continue
        measure = None if applies_to == "other_activity" else (r.get("bgi_measures") or {}).get("name")
        key = (r.get("requirement_type"), r.get("requirement_text"), r.get("document_title"),
               r.get("document_date"), r.get("source_url"))
        if key in grouped:
            if measure and measure not in grouped[key].measure_names:
                grouped[key].measure_names.append(measure)
            continue
        valid_until = r.get("valid_until")
        validity = _validity(valid_until, today)
        # Only a rule without a proven end can be probably expired (the scope review never sets both).
        probably_ended_from = _date(r.get("probably_ended_from")) if validity == "unknown" else None
        grouped[key] = PolicyRequirement(
            requirement_type=r["requirement_type"],
            requirement_text=r["requirement_text"],
            measure_name=measure,
            measure_names=[measure] if measure else [],
            applies_to=applies_to,
            activity=r.get("activity") or None,
            gemeente_name=r.get("gemeente_name") or gemeente_name,
            document_title=r["document_title"],
            document_date=r.get("document_date"),
            source_url=r.get("source_url"),
            subsidy_amount=r.get("subsidy_amount"),
            subsidy_unit=r.get("subsidy_unit"),
            quantitative_value=r.get("quantitative_value"),
            quantitative_unit=r.get("quantitative_unit"),
            valid_until=valid_until,
            validity=validity,
            probably_ended_from=probably_ended_from.isoformat() if probably_ended_from else None,
            validity_source=_text(r.get("validity_source")),
            validity_warning=(_probably_expired_warning(probably_ended_from, r.get("validity_source"), today)
                              if probably_ended_from else None),
            issuer_level=row_issuer_level(r),
        )
    # A rule without an end date in a document whose other rule has expired is possibly expired.
    # Decided on every rule of the document (a read of its own), before the issuer filter and limit.
    # A rule that is probably expired on its own evidence (above) keeps that warning.
    unknown = [q for q in grouped.values() if q.validity == "unknown" and q.validity_warning is None]
    checked = True
    if unknown:
        expired = await _expired_by_document(client, gemeente_code, today,
                                             with_source=any("validity_source" in r for r in rows))
        checked = expired is not None
        for q in unknown:
            document = _document_key({"document_title": q.document_title, "document_date": q.document_date,
                                      "source_url": q.source_url})
            if siblings := (expired or {}).get(document):
                q.validity_warning = _possibly_expired_warning(siblings)
    requirements = [q for q in grouped.values() if level is None or q.issuer_level == level]
    # The municipality's own rules first, then those of other authorities; within each issuer
    # the current rules first, so the limit cuts expired rules before current ones; within each
    # validity band the rules about measures first (_APPLIES_TO_ORDER), so the limit cuts rules
    # about other things before them, never a current rule for an expired one. The sort is
    # stable, so within each of those the order stays by type and newest document first (the read).
    # Issuer before validity: Utrecht's 67 valid provincial rules would otherwise fill the
    # default 20 ahead of its 78 own rules (no end date); issuer_counts covers every issuer.
    requirements.sort(key=lambda q: (_ISSUER_ORDER[q.issuer_level], _currency_band(q),
                                     _APPLIES_TO_ORDER[q.applies_to]))
    issuer_counts: dict[str, int] = {}
    for q in requirements:
        issuer_counts[q.issuer_level] = issuer_counts.get(q.issuer_level, 0) + 1
    truncated = rows_cut or len(requirements) > limit
    # Not counted when the read was cut: rules never read (current ones too) would be missing,
    # and "every rule not shown has expired" could be false.
    expired_left_out = None if rows_cut else sum(q.validity == "expired" for q in requirements[limit:])
    requirements = requirements[:limit]
    not_checked = not checked and any(q.validity == "unknown" and q.validity_warning is None for q in requirements)

    return PolicyResult(
        gemeente_code=gemeente_code,
        gemeente_name=gemeente_name,
        issuer_level=level,
        requirements=requirements,
        issuer_counts=issuer_counts,
        count=len(requirements),
        truncated=truncated,
        expired_left_out=expired_left_out,
        validity_note=VALIDITY_NOT_CHECKED if not_checked else None,
        # When the requirements were extracted from their documents (document_date is per rule).
        last_updated=_latest(r.get("extracted_at") for r in rows),
    )


async def _find_municipalities(
    client: SupabaseReadClient,
    *,
    name: str | None = None,
    province: str | None = None,
    code: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """geo_context.municipalities through bgi_catalog.mcp_find_municipalities.

    geo_context is not exposed over REST (PGRST106); the function in the exposed
    schema is (deploy/supabase/mcp_geo_context.sql). An exact name comes first.
    """
    rows = await client.rpc("mcp_find_municipalities", params={
        "p_name": (name or "").strip() or None,
        "p_province": (province or "").strip() or None,
        "p_code": (code or "").strip() or None,
        "p_limit": limit,
    })
    return rows if isinstance(rows, list) else []


async def lookup_municipality(
    client: SupabaseReadClient,
    name: str | None = None,
    province: str | None = None,
) -> MunicipalityResult:
    """Find municipalities by name or province."""
    name = check_name("name", name)
    province = check_name("province", province)
    rows = await _find_municipalities(client, name=name, province=province, limit=20)

    municipalities = [
        MunicipalityInfo(
            cbs_code=r["cbs_code"],
            name=r["name"],
            province=r.get("province"),
            population=r.get("population"),
            area_km2=float(r["area_km2"]) if r.get("area_km2") else None,
        )
        for r in rows
    ]

    return MunicipalityResult(
        municipalities=municipalities,
        count=len(municipalities),
    )


# -- Tier 2 ----------------------------------------------------------------


_RANK_SCORING = (
    f"{ranking.METHODOLOGY_VERSION}. final_score = the sum over criteria of weight x value (each value 0-100), minus "
    "a deduction where the surface a measure needs is scarce; contributions and place_adjustment show every term. "
    "heat, flood, drought and biodiversity are the catalogue's goal scores, computed by measure_miner's pick rule (per parameter: highest confidence, then Dutch, then "
    "latest, then median); heat is outdoor thermal comfort for people on the street (shade counts only where "
    "recorded; surface and indoor cooling are not counted as air cooling). cost = 100 x (ln 2000 - ln c) / "
    "(ln 2000 - ln 50), clamped to 0-100, with c = build cost + 10 x yearly maintenance cost in EUR per m2 "
    "(from the Dutch price with the latest price year, the median when there are several; lump sums are never "
    "used). The weights are the policy profile's policy_weights (its 'cost' weight is the weight of the cost "
    "criterion); a goal argument raises that goal's weight 1.5x before all weights are scaled to sum to 1. The place "
    f"then multiplies the weights of heat, flood and biodiversity by {place_need.NEED_FACTOR} ^ (2n - 1), with n the "
    "place's percentile (0-1) among the inhabited Dutch buurten: heat = the mean of perceived temperature and "
    "urban heat island; flood = the mean of sealed surface and buildings flooded by a cloudburst; biodiversity = "
    "few trees (n counts as the median when there is no data). The weights are scaled to 1 again by their total T, "
    "so a need gains weight when its multiplier is above the average of all criteria; drought and cost have no need "
    "data and count as the median, so they gain where all needs are low. The multiplier of the goal you ask for is "
    "raised where needed, so that it never weighs less than without the place. A measure that must be built in paving or in open ground loses up to "
    f"{place_need.SURFACE_POINTS:.0f} / T points where that surface is scarcer than in the median buurt "
    f"({place_need.SURFACE_REFERENCE['paved']:.0f}% paved, {place_need.SURFACE_REFERENCE['open_ground']:.0f}% open "
    "ground). A missing score or a price that is not per m2 uses a fixed reference value of the methodology (imputed: "
    "true). completeness is the share of the weight on the measure's own values; a measure with less than 60% "
    "of its goal weight (before the place) on real scores is listed under insufficient_data instead of ranked. "
    "score_range = final_score +/- (5 + 30 x (1 - completeness) + 15 x the weight on a criterion marked under_review), a "
    "heuristic band; measures whose range overlaps the tier's first measure share its tier."
)


def _rank_scoring() -> str:
    """The scoring text, naming the criteria under review as ranking.UNDER_REVIEW_CRITERIA has them now."""
    review = sorted(ranking.UNDER_REVIEW_CRITERIA)
    return f"{_RANK_SCORING} Criteria under review: {', '.join(review) if review else 'none'}."


_CAVEAT_NOT_PLACE_SPECIFIC = (
    "This ranking is not place-specific: there is no heat, rain, tree or surface data for this place on this "
    "server, so it ranks the national catalogue with the policy profile only and the order is the same for "
    "every municipality."
)
_CAVEAT_PLACE_LIMITS = (
    "Not known per place, so not in the order: sewers, soil, groundwater depth, cables, and whether there is a "
    "ditch, canal or bus stop to work on. The heat and flood figures are national models, not measurements at "
    "the site, and which measure needs which surface is a list of this method."
)
_CAVEAT_SITE_INFO_ONLY = (
    "Protected areas and urban form are information only: they never change a score or the order (owner decision "
    "2026-12-10, until each constraint rule has been reviewed). Use feasibility, constraints and urban_form_fit "
    "per measure to discuss the site."
)
_CAVEAT_SCORES = (
    "The goal scores come from the catalogue's performance data (measure_miner's pick rule). Heat is outdoor "
    "thermal comfort for people on the street: shade counts only where it is recorded, and surface or indoor "
    "cooling is not counted as air cooling. Treat positions as indicative: compare tiers, not #1 against #2."
)
_CAVEAT_NO_SITE = (
    "No site was checked: monuments, Natura 2000, groundwater protection, cables and space are not part "
    "of this ranking, so feasibility is not_evaluated for every measure. Give lat and lon, or buurt_code, "
    "to see which protected areas apply there."
)
_CAVEAT_SITE_UNAVAILABLE = (
    "A site was given, but the site check is not available on this server yet (the database function "
    "mcp_site_context is missing): no protected area or urban form was checked, so feasibility is "
    "not_evaluated for every measure."
)
_CAVEAT_URBAN_FORM = (
    "urban_form_fit compares the buurt's CBS urbanity class (from its address density) with the catalogue's "
    "urban_form_suitability tags. It is a heuristic shown as information; it does not screen measures out."
)
_CAVEATS_AFTER = (
    "Municipal policy and subsidies are not part of the score; get_policy_requirements lists them.",
    "Costs are compared only per m2. A measure priced per unit, per metre or as a lump sum shows its real "
    "price, but its cost criterion uses a fixed reference value (imputed).",
)

# The site function's error when it does not exist yet (before the owner runs migration 071):
# PostgREST answers 404 with code PGRST202. The ranking then still answers, without the site.
_FUNCTION_MISSING = "PGRST202"
# The errors migration 071's function raises on purpose. PostgREST passes the SQLSTATE on
# as the body's code: 22023 (a malformed argument) as HTTP 400, P0002 (a well-formed buurt
# code that does not exist) as HTTP 500. Both are answers about the request, not outages.
_SITE_BAD_ARGUMENT = "22023"
_SITE_NO_SUCH_BUURT = "P0002"
# BU + the municipality's 4 digits + wijk and buurt. Usually digits, but Amsterdam's 517
# buurten use letters (BU0363AD01), so the last four may be letters or digits.
_BUURT_CODE_RE = re.compile(r"^BU\d{4}[0-9A-Z]{4}$")


def _site_caveat(site: ranking.Site) -> str:
    where = (f"the point in buurt {site.buurt_name} ({site.buurt_code})" if site.mode == "point"
             else f"buurt {site.buurt_name} ({site.buurt_code})")
    applying = [f"{f.label} ({f.code}" + (f", {f.buurt_share:.0%} of the buurt" if f.buurt_share else "") + ")"
                for f in site.applying]
    checked = [f.label for f in site.layers if f.coverage != "none"]
    if applying:
        found = "applies: " + "; ".join(applying)
    elif checked:
        found = f"none of the checked layers ({', '.join(checked)}) applies"
    else:
        found = "no layer could be checked"
    partial = [f.label for f in site.layers if f.coverage == "partial" and f.status != "applies"]
    gap = (f" The layer of {', '.join(partial)} covers only part of the country, so finding none there means "
           "nothing (not_evaluated)." if partial else "")
    # A layer that is not loaded must never read as "checked, nothing found".
    missing = [f.label for f in site.layers if f.coverage == "none" and f.status != "applies"]
    unchecked = (f" Not checked: {', '.join(missing)} (no national layer is loaded on this server), so "
                 "feasibility stays not_evaluated." if missing else "")
    unshared = [f.label for f in site.layers
                if site.mode == "buurt" and f.coverage == "national" and f.status == "not_evaluated"]
    stale = (f" The buurt shares of {', '.join(unshared)} are not computed yet, so that layer was not "
             "evaluated for this buurt." if unshared else "")
    return (f"Site check at {where}: {found}. A protected area means a permit or an assessment is needed, not "
            "that a measure is impossible; the catalogue's constraint rules are not reviewed yet." + gap +
            unchecked + stale + " Cables, available space, soil and groundwater depth are not checked.")


def _check_site_args(lat: float | None, lon: float | None, buurt_code: str | None) -> tuple[str | None, str | None]:
    """(mode, buurt_code): "point", "buurt" or None, checked before any query."""
    buurt = (buurt_code or "").strip().upper() or None
    if (lat is None) != (lon is None):
        raise ToolError(_error_json(
            "invalid_site", "A site point needs both lat and lon",
            "Give lat and lon together (WGS84), or buurt_code instead, or neither for no site check",
        ))
    if lat is not None and buurt is not None:
        raise ToolError(_error_json(
            "invalid_site", "Give a point (lat and lon) or a buurt_code, not both",
            "Leave out buurt_code to check the point, or lat and lon to check the whole buurt",
        ))
    if lat is not None and lon is not None:
        if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
            raise ToolError(_error_json(
                "invalid_coordinates", f"Coordinates lat={lat}, lon={lon} are outside valid range",
                "Latitude must be -90..90, longitude -180..180",
            ))
        check_coverage(lat, lon, "context")
        return "point", None
    if buurt is not None:
        if not _BUURT_CODE_RE.match(buurt):
            raise ToolError(_error_json(
                "invalid_buurt_code", f"'{echo(buurt_code)}' is not a CBS buurt code",
                "Use BU and 8 characters (e.g. BU03440123, BU0363AD01); get_context_summary gives the code of a point",
            ))
        return "buurt", buurt
    return None, None


def _outside(found_code: str, found_name: str | None, gemeente_code: str, gemeente_name: str) -> ToolError:
    place = f"{found_name} ({found_code})" if found_name else found_code
    return ToolError(_error_json(
        "location_outside_municipality",
        f"The site lies in {place}, not in {gemeente_name} ({gemeente_code})",
        f"Use gemeente_code={found_code} for this site, or give a site inside {gemeente_name}",
    ))


def _postgrest_error(exc: httpx.HTTPStatusError) -> dict[str, Any]:
    try:
        body = exc.response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _function_missing(exc: Exception) -> bool:
    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    code = _postgrest_error(exc).get("code")
    return code == _FUNCTION_MISSING or (code is None and exc.response.status_code == 404)


def _site_refusal(client: SupabaseReadClient, exc: httpx.HTTPStatusError, buurt: str | None) -> ToolError | None:
    """The tool's answer to an error the site function raises on purpose, or None for any other error."""
    code = _postgrest_error(exc).get("code")
    if code == _SITE_NO_SUCH_BUURT:
        # PostgREST sends P0002 as HTTP 500, which the client counted as a failure of the
        # database. The database answered (the buurt does not exist), so record it as an
        # answer: a few mistyped codes must not open the breaker for every caller.
        client.breaker.record_success()
        return ToolError(_error_json(
            "buurt_not_found", f"No buurt with code {buurt}",
            "get_context_summary gives the buurt_code of a point; codes follow the CBS 2024 boundaries",
        ))
    if code == _SITE_BAD_ARGUMENT:
        # Every other argument is checked before the call, so this is a mismatch between the
        # server's checks and the database's: say so rather than blame the caller.
        return ToolError(_error_json(
            "invalid_site", "The site check refused the site arguments",
            "Give lat and lon inside the Netherlands, or a CBS buurt_code (BU and 8 characters)",
        ))
    return None


async def _checked_layers(client: SupabaseReadClient) -> dict[str, tuple[str, bool]] | None:
    """The layers the site check covers, from the database, or None when it cannot say."""
    try:
        rows = await client.rpc("mcp_site_context_layers", params={})
    except httpx.HTTPStatusError as exc:
        if not _function_missing(exc):
            raise
        return None
    return ranking.checked_layers(rows if isinstance(rows, list) else [])


async def _site_context(
    client: SupabaseReadClient, mode: str, lat: float | None, lon: float | None, buurt: str | None,
    gemeente_code: str, gemeente_name: str,
) -> ranking.Site | None:
    """The site, or None when the site function does not exist yet. Refuses a site in another municipality."""
    try:
        rows = await client.rpc("mcp_site_context", params={"p_lat": lat, "p_lon": lon, "p_buurt_code": buurt})
    except httpx.HTTPStatusError as exc:
        refusal = _site_refusal(client, exc, buurt)
        if refusal is not None:
            raise refusal from None
        if not _function_missing(exc):
            raise
        logger.warning("rank_measures: mcp_site_context is missing; ranking without the site")
        # Still refuse a site in another municipality: the point through mcp_context_at, a
        # buurt by its code (BU + the 4 digits of its municipality + wijk and buurt).
        if mode == "point":
            found = await client.rpc("mcp_context_at", params={"p_lat": lat, "p_lon": lon})
            row = found[0] if isinstance(found, list) and found else {}
            code, name = row.get("gemeente_code"), row.get("gemeente_name")
        else:
            code, name = f"GM{(buurt or '')[2:6]}", None
        if code and code != gemeente_code:
            raise _outside(code, name, gemeente_code, gemeente_name) from None
        return None

    site = ranking.parse_site(rows if isinstance(rows, list) else [], mode, await _checked_layers(client))
    if site.buurt_code is None:
        if mode == "point":
            raise ToolError(_error_json(
                "location_not_found", f"No neighbourhood (buurt) found at lat={lat}, lon={lon}",
                "Use a point on land in the Netherlands, or give buurt_code instead",
            ))
        raise ToolError(_error_json(
            "buurt_not_found", f"No buurt with code {buurt}",
            "get_context_summary gives the buurt_code of a point; codes follow the CBS 2024 boundaries",
        ))
    if site.gemeente_code and site.gemeente_code != gemeente_code:
        raise _outside(site.gemeente_code, site.gemeente_name, gemeente_code, gemeente_name)
    return site


async def _constraint_rules(
    client: SupabaseReadClient, site: ranking.Site,
) -> dict[str, dict[str, tuple[str | None, str | None]]]:
    """measure_id -> constraint code -> (compatibility, explanation), for the layers that apply."""
    codes = sorted({f.code for f in site.applying})
    if not codes:
        return {}
    rows = await client.get("measure_constraints", params={
        "select": "measure_id,constraint_type_code,compatibility,explanation",
        "constraint_type_code": f"in.({','.join(codes)})",
        # Ordered, so a measure with two rules for one constraint answers the same way every time.
        "order": "measure_id.asc,constraint_type_code.asc,compatibility.asc",
        "limit": "1000",
    })
    rules: dict[str, dict[str, tuple[str | None, str | None]]] = {}
    for r in rows:
        per_measure = rules.setdefault(str(r.get("measure_id")), {})
        code = str(r.get("constraint_type_code"))
        if code not in per_measure:
            per_measure[code] = (r.get("compatibility"), r.get("explanation"))
    return rules


def _site_detail(site: ranking.Site) -> SiteDetail:
    cls = ranking.urbanity(site.address_density)
    return SiteDetail(
        buurt_code=site.buurt_code,
        buurt_name=site.buurt_name,
        gemeente_code=site.gemeente_code,
        address_density=site.address_density,
        address_density_pct=site.address_density_pct,
        urbanity=f"{cls[1]} (CBS class {cls[0]})" if cls else None,
        layers=[SiteLayerStatus(code=f.code, label=f.label, coverage=f.coverage,  # type: ignore[arg-type]
                                status=f.status, at_point=f.at_point,  # type: ignore[arg-type]
                                buurt_share=f.buurt_share, source=f.source)
                for f in site.layers],
    )


async def _place(
    client: SupabaseReadClient, site: ranking.Site | None, mode: str | None, lat: float | None, lon: float | None,
    buurt: str | None, gemeente_code: str,
) -> place_need.Place | None:
    """The place's climate facts: of the buurt when a site is given, else of the municipality.

    None when the database has none (before platform migration 074 and its data load, or for a
    point in no buurt). Any other failure is raised: ranking without the facts would silently
    answer the same question with another order.
    """
    args: dict[str, Any] = {"p_lat": None, "p_lon": None, "p_buurt_code": None, "p_gemeente_code": None}
    if site is not None:
        args["p_buurt_code"] = site.buurt_code  # the buurt the site check found, so both describe one place
    elif mode == "point":
        args.update(p_lat=lat, p_lon=lon)
    elif mode == "buurt":
        args["p_buurt_code"] = buurt
    else:
        args["p_gemeente_code"] = gemeente_code
    try:
        rows = await client.rpc("mcp_place_need", params=args)
    except httpx.HTTPStatusError as exc:
        if _function_missing(exc):
            logger.warning("rank_measures: mcp_place_need is missing; ranking without the place")
            return None
        refusal = _site_refusal(client, exc, buurt) if mode == "buurt" else None
        if refusal is not None:
            raise refusal from None
        raise
    return place_need.parse(rows if isinstance(rows, list) else [])


def _need_note(need: place_need.Need, weight: ranking.Weight | None) -> str | None:
    notes = []
    if need.percentile is None:
        notes.append("no data: counted as the median buurt")
    elif need.missing:
        notes.append(f"no data here on {_names(need.missing)}: based on {_names(need.based_on)} alone")
    if weight is not None and weight.goal_held:
        notes.append("multiplier raised so that the goal you asked for weighs as much as without the place")
    return "; ".join(notes) or None


def _names(codes: Iterable[str]) -> str:
    return " and ".join(place_need.INDICATOR_NAMES[c] for c in codes)


def _place_used(place: place_need.Place, needs: Mapping[str, place_need.Need],
                weights: Mapping[str, ranking.Weight], effect: str) -> PlaceUsed:
    # The facts the method uses, in the database's order; the rest (e.g. green_pct) stays out.
    used = {code for parts in place_need.NEED_INDICATORS.values() for code, _ in parts}
    used |= set(place_need.SURFACE_INDICATORS.values())
    shown = [i for i in place.indicators.values() if i.code in used]
    return PlaceUsed(
        level=place.level,
        area_code=place.area_code,
        area_name=place.area_name,
        buurt_count=place.buurt_count if place.level == "gemeente" else None,
        residents=place.residents,
        need={c: CriterionNeed(
            need=round(n.percentile, 1) if n.percentile is not None else None,
            multiplier=round(weights[c].multiplier if c in weights else n.multiplier, 3),
            based_on=list(n.based_on),
            note=_need_note(n, weights.get(c)),
        ) for c, n in needs.items()},
        indicators=[PlaceIndicator(
            indicator=i.code, label=i.label, value=round(i.value, 2) if i.value is not None else None, unit=i.unit,
            percentile=round(i.percentile, 1) if i.percentile is not None else None,
            percentile_range=[round(i.p10, 1), round(i.p90, 1)] if i.p10 is not None and i.p90 is not None else None,
        ) for i in shown],
        sources=list(dict.fromkeys(i.source for i in shown if i.source)),
        dataset_versions=list(dict.fromkeys(i.dataset_version for i in shown if i.dataset_version)),
        effect=effect,
    )


def _place_caveat(place: place_need.Place) -> str:
    name = f"{place.area_name} ({place.area_code})" if place.area_name else place.area_code
    if place.level == "buurt":
        known = [label for label, codes in (
            ("heat", ("pet_mean_c", "uhi_mean_c")), ("cloudburst flooding", ("rain_flooded_buildings_pct",)),
            ("trees", ("canopy_pct",)), ("surface", ("sealed_pct", "paved_pct", "open_ground_pct")),
        ) if any(c in place.indicators for c in codes)]
        facts = " and ".join([", ".join(known[:-1]), known[-1]] if len(known) > 1 else known)
        return (f"The order is specific to buurt {name}: what is known of its {facts} weighs in (see place, and "
                "rank_without_place per measure). Small differences in score are not meaningful: compare tiers.")
    return (f"The order uses the average resident's surroundings in {name}: every fact in place is a mean over its "
            "buurten that have a value, weighted by residents, not a share of the municipality's whole area, and a percentile there is "
            "the mean of the buurten's percentiles. The buurten can differ a lot (see percentile_range): give lat "
            "and lon, or buurt_code, for the order of one place. Municipalities that look alike get nearly the same "
            "order.")


def _place_gaps(place: place_need.Place, needs: Mapping[str, place_need.Need]) -> list[str]:
    """What is not known here, in words: a gap must not read as a low need or as plenty of space."""
    out = []
    unknown = [c for c, n in needs.items() if n.percentile is None]
    if unknown:
        out.append(f"No data here on the need for {', '.join(unknown)}: counted as the median buurt, which is not "
                   "the same as a low need.")
    out += [f"No data here on {_names(n.missing)}: the need for {c} rests on {_names(n.based_on)} alone."
            for c, n in needs.items() if n.percentile is not None and n.missing]
    surfaces = [c for c in place_need.SURFACE_INDICATORS.values() if c not in place.indicators]
    if surfaces:
        out.append(f"No data here on {_names(surfaces)}: nothing is deducted for the measures that need it.")
    out += [f"The figure for {_names((i.code,))} covers the buurten of {100 * (i.residents_covered or 0):.0f}% of the "
            "residents; it is unknown in the other buurten." for i in place_need.thinly_covered(place)]
    return out


def _measure_input(row: dict[str, Any]) -> ranking.MeasureInput:
    return ranking.MeasureInput(
        measure_id=str(row["id"]),
        slug=row.get("slug"),
        scores=ranking.measure_scores(row.get("bgi_measure_scores") or []),
        costs=ranking.cost_rows(row.get("measure_costs") or []),
        unit_prices=ranking.unit_prices(row.get("geometry_template")),
        catalogue_capex=ranking.number(row.get("capex_cost_estimate_per_m2")),
        catalogue_updated=row.get("updated_at"),
    )


def _rank_cost(cost: ranking.CostAssessment) -> RankCost:
    return RankCost(
        capex_typical=cost.capex,
        opex_typical=cost.opex,
        unit_basis=cost.unit_basis,
        currency=cost.currency,
        price_year=cost.price_year,
        region=cost.region,
        comparable=cost.comparable,
        ten_year_cost_per_m2=round(cost.ten_year_cost_per_m2, 2) if cost.ten_year_cost_per_m2 is not None else None,
        price_source=cost.price_source,
        prices=[UnitPrice(label=p.label, capex=p.capex, opex=p.opex) for p in cost.prices],
        note=cost.note,
    )


async def rank_measures(
    client: SupabaseReadClient,
    gemeente_code: str,
    goal: str | None = None,
    policy_profile: str = "Balanced",
    limit: int = 10,
    lat: float | None = None,
    lon: float | None = None,
    buurt_code: str | None = None,
) -> RankResult:
    """Rank the BGI catalogue with a policy profile for a place (rank-v3: mcp_server/ranking.py, place_need.py).

    The place (the buurt of a site, else the municipality) shapes the order through its heat,
    cloudburst flooding, trees and surface. With a site (lat and lon, or buurt_code), each
    measure also says which protected areas apply there and whether it fits the buurt's urban
    form: information only, never a score.
    """
    limit = _check_limit(limit, 50)
    goal = _check_goal(goal)

    gemeente_code = check_cbs_code(gemeente_code)
    profile = check_choice("policy_profile", policy_profile, POLICY_PROFILES) or "Balanced"
    mode, buurt = _check_site_args(lat, lon, buurt_code)
    muni_rows = await _find_municipalities(client, code=gemeente_code, limit=1)
    if not muni_rows:
        raise ToolError(_error_json(
            "municipality_not_found",
            f"No municipality found with code '{gemeente_code}'",
            "Use lookup_municipality to find valid codes",
        ))
    gemeente_name = muni_rows[0]["name"]
    site = await _site_context(client, mode, lat, lon, buurt, gemeente_code, gemeente_name) if mode else None
    place = await _place(client, site, mode, lat, lon, buurt, gemeente_code)

    # Get policy weights. An unknown profile used to fall back to Balanced silently while
    # the result still named the requested profile; now it is refused above, and a known
    # profile missing from the database is an error rather than a different ranking.
    profile_rows = await client.get("policy_profiles", params={
        "select": "id,name,policy_weights(goal,weight)",
        "name": f"eq.{profile}",
        "policy_weights.order": "goal.asc",
        "limit": "1",
    })
    profile_weights: dict[str, float] = {}
    if profile_rows:
        for w in profile_rows[0].get("policy_weights") or []:
            if w.get("goal") is not None and w.get("weight") is not None:
                profile_weights[str(w["goal"])] = float(w["weight"])
    try:
        weights, goal_boosted, ignored = ranking.resolve_weights(profile_weights, goal)
    except ValueError:
        raise ToolError(_error_json(
            "policy_profile_not_found",
            f"Policy profile '{profile}' has no weights in the catalog",
            f"Use one of: {', '.join(POLICY_PROFILES)}; report this to the server operator",
        )) from None

    # Every active measure with its scores and costs, in a fixed order (embedded rows
    # included), so the same question always gets the same answer.
    measures_rows = await client.get("bgi_measures", params={
        "select": "id,name,name_nl,slug,category,scale,urban_form_suitability,maintenance_level,"
                  "geometry_template,capex_cost_estimate_per_m2,updated_at,"
                  "bgi_measure_scores(goal,score,updated_at),"
                  "measure_costs(cost_type,value_typical,unit_basis,currency,price_year,region,updated_at)",
        "status": "eq.active",
        "order": "slug.asc.nullslast,id.asc",
        "bgi_measure_scores.order": "goal.asc,score.asc",
        "measure_costs.order": "cost_type.asc,unit_basis.asc,price_year.desc.nullslast,value_typical.asc",
        "limit": _ALL_ACTIVE,
    })
    rows_by_id = {str(m["id"]): m for m in measures_rows}
    inputs = [_measure_input(m) for m in measures_rows]
    plain = ranking.rank(inputs, weights)
    needs = place_need.needs(place)
    weights, total = place_need.localise(weights, needs, goal if goal_boosted else None)
    surface = place_need.surface_terms(place, total)
    outcome = ranking.rank(inputs, weights, {slug: term.points for slug, term in surface.items()})
    before = {s.measure.measure_id: s for s in plain.ranked}
    place_status = place_need.data_status(place)
    rules = await _constraint_rules(client, site) if site else {}

    ranked: list[RankedMeasure] = []
    for s in outcome.ranked[:limit]:
        row = rows_by_id[s.measure.measure_id]
        term = surface.get(s.measure.slug or "")
        # The site check is read after the scores and only labels them: nothing below feeds the order.
        feasibility: str = "not_evaluated"
        constraints: list[SiteConstraint] = []
        fit: str | None = None
        fit_note: str | None = None
        if site is not None:
            feasibility, applying = ranking.feasibility(site, rules.get(s.measure.measure_id, {}))
            constraints = [SiteConstraint(code=c.finding.code, label=c.finding.label, at_point=c.finding.at_point,
                                          buurt_share=c.finding.buurt_share, compatibility=c.compatibility,
                                          explanation=c.explanation) for c in applying]
            fit, fit_note = ranking.urban_form_fit(row.get("urban_form_suitability"), row.get("scale"),
                                                   site.address_density)
        ranked.append(RankedMeasure(
            rank=s.rank,
            tier=s.tier,
            measure_id=s.measure.measure_id,
            name=row["name"],
            name_nl=row.get("name_nl"),
            slug=row.get("slug"),
            category=row["category"],
            final_score=round(s.final, 1),
            score_range=[round(s.low, 1), round(s.high, 1)],
            completeness=round(s.completeness, 3),
            goal_completeness=round(s.goal_completeness, 3),
            contributions=[
                Contribution(criterion=v.criterion, weight=round(v.weight, 4), value=round(v.value, 1),
                             imputed=v.imputed, contribution=round(v.contribution, 2), note=v.note,
                             under_review=v.under_review)
                for v in s.values
            ],
            place_adjustment=PlaceAdjustment(
                points=round(s.deduction, 2) + 0.0, surface=term.surface, share=round(term.share, 1),
                reference=term.reference, note=term.note) if term else None,
            # The place never changes which measures are ranked, so every one has a plain rank.
            rank_without_place=before[s.measure.measure_id].rank,
            final_score_without_place=round(before[s.measure.measure_id].final, 1),
            weakest_criterion=s.weakest,
            cost=_rank_cost(s.cost),
            feasibility=feasibility,  # type: ignore[arg-type]
            constraints=constraints,
            urban_form_fit=fit,  # type: ignore[arg-type]
            urban_form_note=fit_note,
            scale=row.get("scale"),
            urban_form_suitability=row.get("urban_form_suitability"),
            maintenance_level=row.get("maintenance_level"),
            goal_score=round(s.goal_score, 1),
            cost_score=round(s.cost.value, 1),
        ))

    # One short line per measure: the full notes made a limit=3 answer carry ~14 x 4 sentences.
    insufficient = [
        InsufficientMeasure(slug=i.measure.key, name=rows_by_id[i.measure.measure_id]["name"],
                            reason=i.short_reason)
        for i in outcome.insufficient
    ]

    if place is not None and place_status != "no_data":
        caveats = [_place_caveat(place), *_place_gaps(place, needs), _CAVEAT_PLACE_LIMITS, _CAVEAT_SCORES]
    else:
        caveats = [_CAVEAT_NOT_PLACE_SPECIFIC, _CAVEAT_SCORES]
    if site is not None:
        caveats += [_CAVEAT_SITE_INFO_ONLY, _site_caveat(site), _CAVEAT_URBAN_FORM]
    elif mode is not None:
        caveats.append(_CAVEAT_SITE_UNAVAILABLE)
    else:
        caveats.append(_CAVEAT_NO_SITE)
    caveats += _CAVEATS_AFTER
    if goal and not goal_boosted:
        caveats.append(f"The goal '{goal}' has no weight in this ranking (it is not a criterion of "
                       f"{ranking.METHODOLOGY_VERSION} or the profile does not weigh it): the order "
                       "follows the profile's own weights.")
    for criterion, note in ranking.UNDER_REVIEW_CRITERIA.items():
        # The order is driven by a criterion under review (none since measure_miner#37), so
        # say what that means here.
        lead = weights.get(criterion)
        if lead is not None and (goal == criterion or all(lead.weight > w.weight for c, w in weights.items()
                                                          if c != criterion)):
            caveats.append(f"This ranking leans on {criterion}, and its scores are under review ({note}). "
                           f"Do not present the {criterion} order as settled.")
    if ignored:
        caveats.append(f"The profile also weighs {', '.join(ignored)}; {ranking.METHODOLOGY_VERSION} has no "
                       "criterion for that, so it is left out.")

    return RankResult(
        gemeente_code=gemeente_code,
        gemeente_name=gemeente_name,
        policy_profile=profile,
        goal=goal,
        goal_boosted=goal_boosted,
        methodology_version=ranking.METHODOLOGY_VERSION,
        weights={
            c: CriterionWeight(
                weight=round(w.weight, 4),
                profile_weight=w.profile_weight,
                boosted=w.boosted,
                source=f"policy_weights of {profile}" + (", x1.5 for the goal argument" if w.boosted else "")
                       + (f", x{w.multiplier:.2f} so that the goal keeps its weight in {place.area_code}"
                          if place is not None and w.goal_held else
                          f", x{w.multiplier:.2f} for the need of {place.area_code}"
                          if place is not None and w.multiplier != 1.0 else "")
                       + (", then scaled to 1" if w.plain is not None else ""),
                need_multiplier=round(w.multiplier, 3),
                weight_without_place=round(w.without_place, 4),
            )
            for c, w in weights.items()
        },
        goal_weights={c: round(w.weight, 3) for c, w in sorted(weights.items(), key=lambda kv: -kv[1].weight)},
        place=_place_used(place, needs, weights, place_need.effect(outcome, plain))
        if place is not None and place_status != "no_data" else None,
        context_used=RankContext(
            place_need=place_status,
            site=site.mode if site else ("unavailable" if mode else "not_evaluated"),  # type: ignore[arg-type]
            site_detail=_site_detail(site) if site else None,
        ),
        caveats=caveats,
        scoring=_rank_scoring(),
        measures=ranked,
        count=len(ranked),
        insufficient_data=insufficient,
        insufficient_count=len(insufficient),
        # Every active measure took part in the ranking, so all of them date it.
        last_updated=_latest(
            stamp
            for m in measures_rows
            for stamp in (m.get("updated_at"),
                          *(s.get("updated_at") for s in m.get("bgi_measure_scores") or []),
                          *(c.get("updated_at") for c in m.get("measure_costs") or []))
        ),
    )


# avg_income in geo_context.buurt_indicators is CBS "Gemiddeld inkomen per inwoner", loaded as is
# (scripts/build_cbs_buurt_indicators_sql.py, factor 1.0). CBS gives its unit as "x 1 000 euro" in
# both tables (DataProperties of 85984NED and 85618NED, checked 2026-12-22). The year per buurt is
# in buurt_indicators.source, which mcp_context_at does not return.
AVG_INCOME_UNIT = "x 1 000 EUR per inhabitant"
AVG_INCOME_SOURCE = (
    "CBS Kerncijfers wijken en buurten, 'Gemiddeld inkomen per inwoner': the arithmetic mean personal "
    "income per person in private households. From 85984NED (2024, provisional figures) where CBS has "
    "it, else 85618NED (2023): 2023 or 2024, which one is not known per buurt here."
)


async def get_context_summary(
    client: SupabaseReadClient,
    lat: float,
    lon: float,
) -> ContextSummary:
    """Quick environmental context for a point location."""
    if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        raise ToolError(_error_json(
            "invalid_coordinates",
            f"Coordinates lat={lat}, lon={lon} are outside valid range",
            "Latitude must be -90..90, longitude -180..180",
        ))
    check_coverage(lat, lon, "context")

    # The buurt containing the point (else the nearest within 2 km), with its
    # municipality and CBS indicators, in one call to bgi_catalog.mcp_context_at.
    # The old lookup compared WGS84 degrees with neighborhood centroids from an
    # EPSG:28992 table and queried geo_context, which REST does not expose.
    rows = await client.rpc("mcp_context_at", params={"p_lat": lat, "p_lon": lon})
    row: dict[str, Any] = rows[0] if isinstance(rows, list) and rows else {}
    has_income = row.get("avg_income") is not None

    return ContextSummary(
        buurt_code=row.get("buurt_code"),
        buurt_name=row.get("buurt_name"),
        wijk_code=row.get("wijk_code"),
        gemeente_code=row.get("gemeente_code"),
        gemeente_name=row.get("gemeente_name"),
        population_density=row.get("population_density"),
        dist_green_km=row.get("dist_green_km"),
        dist_park_km=row.get("dist_park_km"),
        dist_water_km=row.get("dist_water_km"),
        good_health_pct=row.get("good_health_pct"),
        overweight_pct=row.get("overweight_pct"),
        leefbaarometer_fysiek=row.get("leefbaarometer_fysiek"),
        woz_value=row.get("woz_value"),
        avg_income=row.get("avg_income"),
        avg_income_unit=AVG_INCOME_UNIT if has_income else None,
        avg_income_source=AVG_INCOME_SOURCE if has_income else None,
    )


def _compare_cost_note(cost: ranking.CostAssessment) -> str | None:
    """Why a comparison entry's cost cannot be set against a per-m2 price, if it cannot."""
    if cost.comparable:
        return None
    if cost.price_source == "unit_prices":
        return "priced per unit and setting (see prices); not comparable with per-m2 prices"
    if cost.price_source == "under_review":
        return cost.note
    if cost.unit_basis is None:
        return "no cost on record"
    if cost.unit_basis != "per_m2":
        return f"priced {cost.unit_basis}; compare only with measures priced {cost.unit_basis}"
    return "no per-m2 maintenance cost on record"


async def compare_measures(
    client: SupabaseReadClient,
    measure_slugs: list[str],
) -> CompareResult:
    """Side-by-side comparison of 2-5 measures."""
    # Duplicates are dropped (first occurrence kept) before counting.
    unique = list(dict.fromkeys(s.strip() for s in measure_slugs if s and s.strip()))
    if not (2 <= len(unique) <= 5):
        raise ToolError(_error_json(
            "invalid_input",
            f"Got {len(unique)} distinct measure slug(s); a comparison needs 2 to 5",
            "Provide 2-5 different measure slugs (search_bgi_measures lists them)",
        ))

    entries: list[ComparisonEntry] = []
    not_found: list[str] = []
    stamps: list[str | None] = []
    for slug in unique:
        # A slug or a UUID (14 measures have no slug yet); get_measure_detail checks it
        # before any query, so a malformed reference is simply not found.
        try:
            detail, row = await _measure_detail(client, slug)
        except ToolError:
            not_found.append(echo(slug))
            continue

        stamps.append(detail.last_updated)
        # The three parameters compared, by the same rule as the detail. A source that gives only
        # a range leaves the value null; the range goes in ranges, so it does not read as no data.
        facts = {p.parameter_key: p for p in detail.performance}
        values: dict[str, float | None] = {}
        ranges: dict[str, str] = {}
        for field, key in (("retention_mm", "retention_capacity_mm"),
                           ("cooling_effect_deg_c", "cooling_effect_deg_c"),
                           ("infiltration_rate_mm_hr", "infiltration_rate_mm_hr")):
            fact = facts.get(key)
            values[field] = fact.value_typical if fact else None
            if fact and (text := range_text(fact)):
                ranges[field] = text

        # Costs by the same rule as rank_measures (mcp_server/ranking.py): one row per
        # cost type, chosen the same way every time, always with its unit. The first row
        # used to win, in any unit, so a tree's per-unit price sat next to a per-m2 price.
        cost = ranking.assess_cost(
            ranking.cost_rows(c.model_dump() for c in detail.costs),
            [ranking.UnitPrice(p.label, p.capex, p.opex) for p in detail.unit_prices],
            ranking.number(row.get("capex_cost_estimate_per_m2")),
            row.get("updated_at"),
        )

        entries.append(ComparisonEntry(
            name=detail.name,
            slug=detail.slug,
            category=detail.category,
            scale=detail.scale,
            maintenance_level=detail.maintenance_level,
            goal_scores={s.goal: s.score for s in detail.goal_scores},
            capex_typical=cost.capex,
            opex_typical=cost.opex,
            unit_basis=cost.unit_basis,
            currency=cost.currency,
            price_year=cost.price_year,
            prices=list(detail.unit_prices),
            cost_note=_compare_cost_note(cost),
            retention_mm=values["retention_mm"],
            cooling_effect_deg_c=values["cooling_effect_deg_c"],
            infiltration_rate_mm_hr=values["infiltration_rate_mm_hr"],
            ranges=ranges,
            data_completeness=detail.data_completeness,
        ))

    if not entries:
        raise ToolError(_error_json(
            "measure_not_found",
            f"None of the slugs match an active measure: {', '.join(not_found)}",
            "Use search_bgi_measures to find valid slugs",
        ))

    return CompareResult(
        measures=entries,
        count=len(entries),
        not_found=not_found,
        last_updated=_latest(stamps),
    )
