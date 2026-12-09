"""MCP tool implementations for BGI catalog, policy, ranking, and geography.

Each tool queries Supabase via PostgREST and returns structured results.
"""

from __future__ import annotations

import datetime
import logging
from collections.abc import Iterable
from typing import Any, Literal

from mcp.server.mcpserver.exceptions import ToolError

from mcp_server.catalog_schemas import (
    CoBenefit,
    CompareResult,
    ComparisonEntry,
    Constraint,
    ContextSummary,
    CostEntry,
    GoalScore,
    MeasureDetail,
    MeasureSummary,
    MunicipalityInfo,
    MunicipalityResult,
    PerformanceParam,
    PolicyRequirement,
    PolicyResult,
    RankedMeasure,
    RankResult,
    SearchMeasuresResult,
    SiteRequirements,
)
from mcp_server.supabase_client import SupabaseReadClient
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
        "order": "data_completeness.desc.nullslast",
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
    # A UUID or a slug, checked: anything else is not_found before any query (a
    # 36-character non-UUID used to reach PostgREST as id=eq.<text> and come back as a
    # server fault).
    filter_key, ref = measure_ref(measure_id_or_slug)
    filter_val = f"eq.{ref}"

    params = {
        "select": "*,bgi_measure_scores(goal,score,confidence,updated_at)",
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
    perf_rows = await client.get("measure_performance", params={
        "measure_id": f"eq.{measure_id}",
        "select": "parameter_key,value_typical,value_min,value_max,confidence,updated_at,"
                  "parameter_units(unit_symbol,display_name)",
    })
    cost_rows = await client.get("measure_costs", params={
        "measure_id": f"eq.{measure_id}",
        "select": "cost_type,value_typical,value_low,value_high,unit_basis,currency,confidence,updated_at",
    })
    co_benefit_rows = await client.get("measure_co_benefits", params={
        "measure_id": f"eq.{measure_id}",
        "select": "benefit_category,impact_level,description",
    })
    constraint_rows = await client.get("measure_constraints", params={
        "measure_id": f"eq.{measure_id}",
        "select": "constraint_type_code,compatibility,penalty_factor,explanation",
    })
    site_req_rows = await client.get("measure_site_requirements", params={
        "measure_id": f"eq.{measure_id}",
        "select": "min_area_m2,max_slope_pct,suitable_soil_types,"
                  "max_groundwater_depth_m,requires_structural_check,"
                  "min_sun_hours_day,shade_tolerance",
    })
    # Count evidence
    evidence_rows = await client.get("measure_evidence", params={
        "select": "id",
        "id": f"in.({','.join(s.get('evidence_id', '') for s in perf_rows + cost_rows if s.get('evidence_id'))})" if any(s.get("evidence_id") for s in perf_rows + cost_rows) else "eq.00000000-0000-0000-0000-000000000000",
        "limit": "0",
    })

    scores = [
        GoalScore(goal=s["goal"], score=s["score"], confidence=s.get("confidence"))
        for s in measure.get("bgi_measure_scores", [])
    ]

    performance = [
        PerformanceParam(
            parameter_key=p["parameter_key"],
            display_name=(p.get("parameter_units") or {}).get("display_name"),
            value_typical=p.get("value_typical"),
            value_min=p.get("value_min"),
            value_max=p.get("value_max"),
            unit=(p.get("parameter_units") or {}).get("unit_symbol"),
            confidence=p.get("confidence"),
        )
        for p in perf_rows
    ]

    costs = [
        CostEntry(
            cost_type=c["cost_type"],
            value_typical=c.get("value_typical"),
            value_low=c.get("value_low"),
            value_high=c.get("value_high"),
            unit_basis=c.get("unit_basis", "per_m2"),
            currency=c.get("currency", "EUR"),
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

    return MeasureDetail(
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
        performance=performance,
        costs=costs,
        co_benefits=co_benefits,
        constraints=constraints,
        site_requirements=site_reqs,
        evidence_count=len(evidence_rows),
        last_updated=_latest([
            measure.get("updated_at"),
            *((s or {}).get("updated_at") for s in measure.get("bgi_measure_scores") or []),
            *(p.get("updated_at") for p in perf_rows),
            *(c.get("updated_at") for c in cost_rows),
        ]),
    )


def _validity(valid_until: str | None, today: datetime.date) -> Literal["valid", "expired", "unknown"]:
    if not valid_until:
        return "unknown"
    try:
        end = datetime.date.fromisoformat(str(valid_until)[:10])
    except ValueError:
        return "unknown"
    return "valid" if end >= today else "expired"


async def get_policy_requirements(
    client: SupabaseReadClient,
    gemeente_code_or_name: str,
    measure_slug: str | None = None,
    limit: int = 20,
) -> PolicyResult:
    """Per-municipality regulatory requirements from Officiele Bekendmakingen."""
    limit = _check_limit(limit, 100)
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
        "order": "requirement_type,document_date.desc",
        # One rule comes back once per linked measure, so limit counts requirements after
        # grouping (below), not rows: count and truncated used to disagree (19, truncated).
        "limit": str(_POLICY_ROW_CAP + 1),
    }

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
        measure = (r.get("bgi_measures") or {}).get("name")
        key = (r.get("requirement_type"), r.get("requirement_text"), r.get("document_title"),
               r.get("document_date"), r.get("source_url"))
        if key in grouped:
            if measure and measure not in grouped[key].measure_names:
                grouped[key].measure_names.append(measure)
            continue
        valid_until = r.get("valid_until")
        grouped[key] = PolicyRequirement(
            requirement_type=r["requirement_type"],
            requirement_text=r["requirement_text"],
            measure_name=measure,
            measure_names=[measure] if measure else [],
            gemeente_name=r.get("gemeente_name") or gemeente_name,
            document_title=r["document_title"],
            document_date=r.get("document_date"),
            source_url=r.get("source_url"),
            subsidy_amount=r.get("subsidy_amount"),
            subsidy_unit=r.get("subsidy_unit"),
            quantitative_value=r.get("quantitative_value"),
            quantitative_unit=r.get("quantitative_unit"),
            valid_until=valid_until,
            validity=_validity(valid_until, today),
        )
    requirements = list(grouped.values())
    truncated = rows_cut or len(requirements) > limit
    requirements = requirements[:limit]

    return PolicyResult(
        gemeente_code=gemeente_code,
        gemeente_name=gemeente_name,
        requirements=requirements,
        count=len(requirements),
        truncated=truncated,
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
    "final_score = 0.7 * goal_score + 0.3 * cost_score. goal_score = the sum over goals of "
    "the measure's catalog score (0-100) times goal_weights. cost_score = max(0, 100 - 0.3 * "
    "typical capex in EUR per unit), 40 when the capex is unknown. A goal argument raises that "
    "goal's profile weight 1.5x before the weights are scaled to sum to 1."
)


async def rank_measures(
    client: SupabaseReadClient,
    gemeente_code: str,
    goal: str | None = None,
    policy_profile: str = "Balanced",
    limit: int = 10,
) -> RankResult:
    """Rank BGI measures for a municipality using policy-weighted scoring."""
    limit = _check_limit(limit, 50)
    goal = _check_goal(goal)

    gemeente_code = check_cbs_code(gemeente_code)
    profile = check_choice("policy_profile", policy_profile, POLICY_PROFILES) or "Balanced"
    muni_rows = await _find_municipalities(client, code=gemeente_code, limit=1)
    if not muni_rows:
        raise ToolError(_error_json(
            "municipality_not_found",
            f"No municipality found with code '{gemeente_code}'",
            "Use lookup_municipality to find valid codes",
        ))
    gemeente_name = muni_rows[0]["name"]

    # Get policy weights. An unknown profile used to fall back to Balanced silently while
    # the result still named the requested profile; now it is refused above, and a known
    # profile missing from the database is an error rather than a different ranking.
    profile_rows = await client.get("policy_profiles", params={
        "select": "id,name,policy_weights(goal,weight)",
        "name": f"eq.{profile}",
        "limit": "1",
    })
    if not profile_rows:
        raise ToolError(_error_json(
            "policy_profile_not_found",
            f"Policy profile '{profile}' has no weights in the catalog",
            f"Use one of: {', '.join(POLICY_PROFILES)}; report this to the server operator",
        ))

    weights: dict[str, float] = {}
    if profile_rows:
        for w in profile_rows[0].get("policy_weights", []):
            weights[w["goal"]] = float(w["weight"])

    # Boost the requested goal
    goal_boosted = bool(goal and goal in weights)
    if goal and goal_boosted:
        weights[goal] = weights[goal] * 1.5

    # Normalize weights
    total_w = sum(weights.values()) or 1.0
    weights = {k: v / total_w for k, v in weights.items()}

    weights_shown = {g: round(w, 3) for g, w in sorted(weights.items(), key=lambda kv: -kv[1])}

    # Get all active measures with scores and costs
    measures_rows = await client.get("bgi_measures", params={
        "select": "id,name,name_nl,slug,category,maintenance_level,updated_at,"
                  "bgi_measure_scores(goal,score,updated_at),"
                  "measure_costs(cost_type,value_typical,updated_at)",
        "status": "eq.active",
        "limit": "100",
    })

    # Score each measure
    scored: list[dict[str, Any]] = []
    for m in measures_rows:
        scores_map: dict[str, int] = {}
        for s in m.get("bgi_measure_scores", []):
            scores_map[s["goal"]] = s["score"]

        # Weighted goal score (0-100)
        goal_score = sum(
            scores_map.get(g, 0) * w for g, w in weights.items()
        )

        # Cost score (inverse: cheaper = higher score)
        capex = next(
            (c["value_typical"] for c in m.get("measure_costs", [])
             if c["cost_type"] == "capex" and c.get("value_typical")),
            None,
        )
        cost_score = max(0.0, 100.0 - (capex or 200.0) * 0.3)

        final_score = goal_score * 0.7 + cost_score * 0.3

        scored.append({
            "measure": m,
            "goal_score": round(goal_score, 1),
            "cost_score": round(cost_score, 1),
            "final_score": round(final_score, 1),
        })

    scored.sort(key=lambda x: x["final_score"], reverse=True)
    scored = scored[:limit]

    ranked = [
        RankedMeasure(
            rank=i + 1,
            measure_id=s["measure"]["id"],
            name=s["measure"]["name"],
            name_nl=s["measure"].get("name_nl"),
            slug=s["measure"].get("slug"),
            category=s["measure"]["category"],
            final_score=s["final_score"],
            goal_score=s["goal_score"],
            cost_score=s["cost_score"],
            maintenance_level=s["measure"].get("maintenance_level"),
            feasibility="feasible",
        )
        for i, s in enumerate(scored)
    ]

    return RankResult(
        gemeente_code=gemeente_code,
        gemeente_name=gemeente_name,
        policy_profile=profile,
        goal=goal,
        goal_boosted=goal_boosted,
        goal_weights=weights_shown,
        scoring=_RANK_SCORING,
        measures=ranked,
        count=len(ranked),
        # Every active measure took part in the ranking, so all of them date it.
        last_updated=_latest(
            stamp
            for m in measures_rows
            for stamp in (m.get("updated_at"),
                          *(s.get("updated_at") for s in m.get("bgi_measure_scores") or []),
                          *(c.get("updated_at") for c in m.get("measure_costs") or []))
        ),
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
    )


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
            detail = await get_measure_detail(client, slug)
        except ToolError:
            not_found.append(echo(slug))
            continue

        stamps.append(detail.last_updated)
        # Extract key performance params
        retention = next(
            (p.value_typical for p in detail.performance
             if p.parameter_key == "retention_capacity_mm"), None
        )
        cooling = next(
            (p.value_typical for p in detail.performance
             if p.parameter_key == "cooling_effect_deg_c"), None
        )
        infiltration = next(
            (p.value_typical for p in detail.performance
             if p.parameter_key == "infiltration_rate_mm_hr"), None
        )

        # Extract costs
        capex = next(
            (c.value_typical for c in detail.costs if c.cost_type == "capex"), None
        )
        opex = next(
            (c.value_typical for c in detail.costs if c.cost_type == "opex_annual"), None
        )

        entries.append(ComparisonEntry(
            name=detail.name,
            slug=detail.slug,
            category=detail.category,
            scale=detail.scale,
            maintenance_level=detail.maintenance_level,
            goal_scores={s.goal: s.score for s in detail.goal_scores},
            capex_typical=capex,
            opex_typical=opex,
            retention_mm=retention,
            cooling_effect_deg_c=cooling,
            infiltration_rate_mm_hr=infiltration,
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
