"""BGI catalog tools: PostgREST filter safety, goal ordering, input checks, policy lookup.

From Iust's MCP test report (2026-12-04): keyword="zzqq" found nothing while
keyword="zzqq,slug.neq.x" found 30 measures (the keyword went unquoted into an
``or=(...)`` logic tree, so a caller could add filter conditions); goal=heat
returned measures scoring 39 while two roofs score 65 (the limit cut by completeness
before the goal sort); goal="xyz", duplicate slugs and unknown slugs passed silently.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_server import catalog_tools


def _measure(i: int, *, heat: int | None = None, completeness: float = 50.0) -> dict:
    scores = [{"goal": "flood", "score": 50, "confidence": "medium"}]
    if heat is not None:
        scores.append({"goal": "heat", "score": heat, "confidence": "medium"})
    return {
        "id": f"00000000-0000-0000-0000-{i:012d}", "name": f"Measure {i}", "slug": f"m-{i}",
        "category": "heat_mitigation", "data_completeness": completeness,
        "bgi_measure_scores": scores,
    }


# -- search_bgi_measures: filter injection ----------------------------------


@pytest.mark.asyncio
async def test_keyword_with_postgrest_syntax_stays_one_quoted_value():
    client = AsyncMock()
    client.get.return_value = []
    await catalog_tools.search_bgi_measures(client, keyword="zzqq,slug.neq.x")
    params = client.get.call_args.kwargs["params"]
    assert params["or"] == (
        '(name.ilike."*zzqq,slug.neq.x*",'
        'name_nl.ilike."*zzqq,slug.neq.x*",'
        'description.ilike."*zzqq,slug.neq.x*")'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("keyword", ['a")\\b', "%", "gr_en", "dak*", "') OR 1=1--", "x;y", "a=b"])
async def test_wildcards_and_query_syntax_in_a_keyword_are_refused(keyword):
    """We refuse these, not the database (Iust 2026-12-09: % listed the whole catalog,
    ') OR 1=1-- got a 403 from Supabase's firewall)."""
    client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_keyword"):
        await catalog_tools.search_bgi_measures(client, keyword=keyword)
    client.get.assert_not_called()


@pytest.mark.asyncio
async def test_ordinary_keywords_still_search_quoted():
    client = AsyncMock()
    client.get.return_value = []
    await catalog_tools.search_bgi_measures(client, keyword="Wadi's & groen-blauw (dak)")
    assert client.get.call_args.kwargs["params"]["or"].startswith(
        "(name.ilike.\"*Wadi's & groen-blauw (dak)*\",")


@pytest.mark.asyncio
async def test_overlong_keyword_is_an_error():
    client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_keyword"):
        await catalog_tools.search_bgi_measures(client, keyword="x" * 101)
    client.get.assert_not_called()


@pytest.mark.asyncio
async def test_blank_keyword_adds_no_filter():
    client = AsyncMock()
    client.get.return_value = []
    await catalog_tools.search_bgi_measures(client, keyword="   ")
    assert "or" not in client.get.call_args.kwargs["params"]


# -- search_bgi_measures: goal ----------------------------------------------


@pytest.mark.asyncio
async def test_goal_sorts_all_matches_before_the_limit():
    """fails_when=the limit is applied before the goal sort (the 39-vs-65 heat bug)."""
    rows = [_measure(i, heat=30 + i, completeness=100 - i) for i in range(10)]
    rows.append(_measure(98, heat=65, completeness=1.0))   # least complete, best for heat
    rows.append(_measure(99, heat=None, completeness=99.0))  # no heat score: last
    client = AsyncMock()
    client.get.return_value = rows
    result = await catalog_tools.search_bgi_measures(client, goal="heat", limit=3)
    assert client.get.call_args.kwargs["params"]["limit"] == "100"
    assert [m.slug for m in result.measures] == ["m-98", "m-9", "m-8"]
    assert result.count == 3


@pytest.mark.asyncio
async def test_without_goal_the_limit_goes_to_postgrest():
    client = AsyncMock()
    client.get.return_value = []
    await catalog_tools.search_bgi_measures(client, limit=7)
    assert client.get.call_args.kwargs["params"]["limit"] == "7"


@pytest.mark.asyncio
@pytest.mark.parametrize("goal", ["xyz", "Heat"])
async def test_unknown_goal_is_an_error(goal):
    client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_goal"):
        await catalog_tools.search_bgi_measures(client, goal=goal)
    with pytest.raises(ToolError, match="invalid_goal"):
        await catalog_tools.rank_measures(client, "GM0599", goal=goal)
    client.get.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -3])
async def test_limit_below_one_is_an_error(limit):
    client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_limit"):
        await catalog_tools.search_bgi_measures(client, limit=limit)


# -- compare_measures --------------------------------------------------------


def _detail_client(known: set[str]) -> AsyncMock:
    """A client whose bgi_measures lookup knows the given slugs; related tables are empty."""
    async def get(table, *, schema="bgi_catalog", params=None):
        if table == "bgi_measures":
            slug = params.get("slug", "").removeprefix("eq.")
            if slug in known:
                return [{"id": f"id-{slug}", "name": slug, "slug": slug, "category": "biodiversity",
                         "bgi_measure_scores": []}]
            return []
        return []
    client = AsyncMock()
    client.get.side_effect = get
    return client


@pytest.mark.asyncio
async def test_compare_drops_duplicates_and_reports_unknown_slugs():
    client = _detail_client({"rain-garden", "tree-trench"})
    result = await catalog_tools.compare_measures(
        client, ["rain-garden", "rain-garden", "tree-trench", "green-roof"],
    )
    assert [m.slug for m in result.measures] == ["rain-garden", "tree-trench"]
    assert result.not_found == ["green-roof"]


@pytest.mark.asyncio
@pytest.mark.parametrize("slugs", [["rain-garden", "rain-garden"], ["a", "b", "c", "d", "e", "f"], []])
async def test_compare_needs_two_to_five_distinct_slugs(slugs):
    with pytest.raises(ToolError, match="invalid_input"):
        await catalog_tools.compare_measures(_detail_client(set()), slugs)


@pytest.mark.asyncio
async def test_compare_with_no_known_slug_is_an_error():
    with pytest.raises(ToolError, match="measure_not_found"):
        await catalog_tools.compare_measures(_detail_client(set()), ["green-roof", "bioswale"])


@pytest.mark.asyncio
async def test_compare_shows_costs_with_their_unit_by_the_ranking_rule():
    """Iust/eval 2026-12-10: a per-tree price sat next to per-m2 prices without a unit, and
    the first of several capex rows won (water-square 66.19 from 2013 against 500 from 2025)."""
    costs = {
        "water-square": [
            {"cost_type": "capex", "value_typical": 66.19, "unit_basis": "per_m2", "currency": "EUR",
             "price_year": 2013, "region": "NL"},
            {"cost_type": "capex", "value_typical": 500, "unit_basis": "per_m2", "currency": "EUR",
             "price_year": 2025, "region": "NL"},
            {"cost_type": "opex_annual", "value_typical": 75000, "unit_basis": "lump_sum", "currency": "EUR",
             "price_year": 2018, "region": "NL"},
            {"cost_type": "opex_annual", "value_typical": 20, "unit_basis": "per_m2", "currency": "EUR",
             "price_year": 2025, "region": "NL"},
        ],
        "tree-trench": [
            {"cost_type": "capex", "value_typical": 1500, "unit_basis": "per_unit", "currency": "EUR",
             "price_year": 2025, "region": "NL"},
            {"cost_type": "opex_annual", "value_typical": 40, "unit_basis": "per_unit", "currency": "EUR",
             "price_year": 2025, "region": "NL"},
        ],
    }

    async def get(table, *, schema="bgi_catalog", params=None):
        if table == "bgi_measures":
            slug = params.get("slug", "").removeprefix("eq.")
            return [{"id": f"id-{slug}", "name": slug, "slug": slug, "category": "biodiversity",
                     "bgi_measure_scores": []}]
        if table == "measure_costs":
            assert "price_year" in params["select"] and "order" in params
            return costs[params["measure_id"].removeprefix("eq.id-")]
        return []

    client = AsyncMock()
    client.get.side_effect = get
    result = await catalog_tools.compare_measures(client, ["water-square", "tree-trench"])
    square, trench = result.measures
    assert (square.capex_typical, square.opex_typical, square.unit_basis, square.price_year) == (500, 20, "per_m2", 2025)
    assert square.cost_note is None
    assert (trench.capex_typical, trench.opex_typical, trench.unit_basis) == (1500, 40, "per_unit")
    assert "per_unit" in (trench.cost_note or "")


# -- get_policy_requirements --------------------------------------------------


@pytest.mark.asyncio
async def test_policy_name_is_resolved_from_policy_rows_not_geo_context():
    """geo_context is not exposed over REST (PGRST106 -> HTTP 406 for every name)."""
    calls = []

    async def get(table, *, schema="bgi_catalog", params=None):
        calls.append((schema, table, params))
        if params.get("select") == "gemeente_code,gemeente_name":
            return [{"gemeente_code": "GM0400", "gemeente_name": "Den Helder"},
                    {"gemeente_code": "GM0518", "gemeente_name": "Den Haag"}]
        return []

    client = AsyncMock()
    client.get.side_effect = get
    result = await catalog_tools.get_policy_requirements(client, "den haag")
    assert result.gemeente_code == "GM0518"
    assert all(schema == "bgi_catalog" for schema, _, _ in calls)
    assert calls[-1][2]["gemeente_code"] == "eq.GM0518"


@pytest.mark.asyncio
async def test_policy_code_is_normalized_and_needs_no_lookup():
    client = AsyncMock()
    client.get.return_value = []
    result = await catalog_tools.get_policy_requirements(client, " gm0599 ")
    assert result.gemeente_code == "GM0599"
    assert client.get.call_count == 1
    assert client.get.call_args.kwargs["params"]["gemeente_code"] == "eq.GM0599"


@pytest.mark.asyncio
async def test_policy_by_code_answers_with_the_name():
    """Iust 2026-12-09: gemeente_name was the code when called with a code."""
    client = AsyncMock()
    client.get.return_value = [_policy_row("Dak vergroenen", "Green Roof")]
    result = await catalog_tools.get_policy_requirements(client, "GM0599")
    assert result.gemeente_name == "Rotterdam"


@pytest.mark.asyncio
async def test_policy_limit_counts_requirements_not_rows():
    """Iust 2026-12-09: count 19 with truncated true. One rule linked to two measures is two
    rows but one requirement; limit and truncated now count requirements."""
    rows = [_policy_row("Regel A", "Green Roof"), _policy_row("Regel A", "Blue Roof"),
            _policy_row("Regel B", "Green Roof")]
    client = AsyncMock()
    client.get.return_value = rows
    full = await catalog_tools.get_policy_requirements(client, "GM0599", limit=2)
    assert (full.count, full.truncated) == (2, False)
    cut = await catalog_tools.get_policy_requirements(client, "GM0599", limit=1)
    assert (cut.count, cut.truncated) == (1, True)


@pytest.mark.asyncio
async def test_policy_unknown_name_is_not_found():
    client = AsyncMock()
    client.get.return_value = []
    with pytest.raises(ToolError, match="municipality_not_found"):
        await catalog_tools.get_policy_requirements(client, "Atlantis")


def _policy_row(text: str, measure: str | None, *, valid_until: str | None = None, **extra: object) -> dict:
    row = {"requirement_type": "subsidy", "requirement_text": text, "gemeente_name": "Rotterdam",
           "document_title": "Subsidieregeling Duurzaam Dak", "document_date": "2021-03-01",
           "source_url": "https://example.test/gmb-2021-1",
           "bgi_measures": {"name": measure, "slug": None} if measure else None, **extra}
    if valid_until is not None:
        row["valid_until"] = valid_until
    return row


@pytest.mark.asyncio
async def test_policy_rule_linked_to_several_measures_is_shown_once():
    """#51: the same subsidy was listed three times, once per linked measure."""
    client = AsyncMock()
    client.get.return_value = [
        _policy_row("Subsidie groen dak", "Extensive green roof"),
        _policy_row("Subsidie groen dak", "Intensive green roof"),
        _policy_row("Subsidie groen dak", "Blue-green roof"),
        _policy_row("Subsidie geveltuin", "Facade garden"),
    ]
    result = await catalog_tools.get_policy_requirements(client, "GM0599")
    assert result.count == 2
    roof = result.requirements[0]
    assert roof.measure_names == ["Extensive green roof", "Intensive green roof", "Blue-green roof"]
    assert roof.measure_name == "Extensive green roof"


@pytest.mark.asyncio
@pytest.mark.parametrize(("valid_until", "validity"), [
    (None, "unknown"),          # before mcp_04, or no end date in the document
    ("2022-12-31", "expired"),
    ("2999-01-01", "valid"),
    ("not a date", "unknown"),
])
async def test_policy_without_end_date_is_never_open(valid_until: str | None, validity: str):
    """#51: 2021/2022 subsidies without an end date looked open."""
    client = AsyncMock()
    client.get.return_value = [_policy_row("Subsidie groen dak", "Extensive green roof", valid_until=valid_until)]
    result = await catalog_tools.get_policy_requirements(client, "GM0599")
    assert result.requirements[0].validity == validity
    assert result.requirements[0].valid_until == valid_until


@pytest.mark.asyncio
async def test_policy_query_asks_for_every_column():
    """"*" so valid_until shows up once the migration adds it, without breaking before."""
    client = AsyncMock()
    client.get.return_value = []
    await catalog_tools.get_policy_requirements(client, "GM0599")
    assert client.get.call_args.kwargs["params"]["select"] == "*,bgi_measures(name,slug)"
    await catalog_tools.get_policy_requirements(client, "GM0599", "extensive-green-roof")
    assert client.get.call_args.kwargs["params"]["select"] == "*,bgi_measures!inner(name,slug)"


# -- geo_context through bgi_catalog functions ---------------------------------
# Iust's report: lookup_municipality, get_context_summary and rank_measures queried
# geo_context over REST and got PGRST106 (HTTP 406) on every call. They now call
# bgi_catalog.mcp_find_municipalities / mcp_context_at (deploy/supabase/mcp_geo_context.sql).


@pytest.mark.asyncio
async def test_lookup_municipality_calls_the_catalog_function():
    client = AsyncMock()
    client.rpc.return_value = [
        {"cbs_code": "GM0599", "name": "Rotterdam", "province": "Zuid-Holland",
         "population": 670610, "area_km2": 324.14},
    ]
    result = await catalog_tools.lookup_municipality(client, name=" Rotter ", province="")
    client.rpc.assert_awaited_once_with("mcp_find_municipalities", params={
        "p_name": "Rotter", "p_province": None, "p_code": None, "p_limit": 20,
    })
    client.get.assert_not_called()
    assert result.count == 1
    assert result.municipalities[0].cbs_code == "GM0599"
    assert result.municipalities[0].area_km2 == pytest.approx(324.14)


@pytest.mark.asyncio
async def test_lookup_municipality_with_no_match_is_an_empty_list():
    client = AsyncMock()
    client.rpc.return_value = []
    result = await catalog_tools.lookup_municipality(client, name="Atlantis")
    assert result.count == 0
    assert result.municipalities == []


@pytest.mark.asyncio
async def test_rank_measures_resolves_the_code_through_the_catalog_function():
    client = AsyncMock()
    client.rpc.return_value = [{"cbs_code": "GM0599", "name": "Rotterdam"}]

    async def get(table: str, **kwargs):  # type: ignore[no-untyped-def]
        if table == "policy_profiles":
            return [{"id": 1, "name": "Balanced", "policy_weights": [{"goal": "flood", "weight": 1}]}]
        return []

    client.get.side_effect = get
    result = await catalog_tools.rank_measures(client, " gm0599 ")
    assert client.rpc.call_args.args == ("mcp_find_municipalities",)
    assert client.rpc.call_args.kwargs["params"]["p_code"] == "GM0599"
    assert client.rpc.call_args.kwargs["params"]["p_limit"] == 1
    assert (result.gemeente_code, result.gemeente_name) == ("GM0599", "Rotterdam")


@pytest.mark.asyncio
async def test_rank_measures_shows_its_weights_and_formula():
    """Iust 2026-12-09: a policy maker could not follow the ranking without the weights."""
    client = AsyncMock()
    client.rpc.return_value = [{"cbs_code": "GM0599", "name": "Rotterdam"}]

    async def get(table: str, **kwargs):  # type: ignore[no-untyped-def]
        if table == "policy_profiles":
            return [{"id": 1, "name": "Balanced",
                     "policy_weights": [{"goal": "flood", "weight": 1}, {"goal": "heat", "weight": 1}]}]
        return []

    client.get.side_effect = get
    result = await catalog_tools.rank_measures(client, "GM0599", goal="heat")
    assert result.goal_weights == {"heat": 0.6, "flood": 0.4}  # 1.5 : 1 after the boost
    assert result.weights["heat"].boosted and not result.weights["flood"].boosted
    assert result.weights["heat"].weight == pytest.approx(0.6)
    assert result.methodology_version == "rank-v2"
    assert "weight x value" in result.scoring


@pytest.mark.asyncio
async def test_rank_measures_unknown_code_is_not_found():
    client = AsyncMock()
    client.rpc.return_value = []
    with pytest.raises(ToolError, match="municipality_not_found"):
        await catalog_tools.rank_measures(client, "GM9999")
    client.get.assert_not_called()


@pytest.mark.asyncio
async def test_rank_measures_blank_code_is_an_error_not_the_first_municipality():
    """fails_when=a blank code reaches the function, which then matches every municipality."""
    client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_gemeente_code"):
        await catalog_tools.rank_measures(client, "   ")
    client.rpc.assert_not_called()


@pytest.mark.asyncio
async def test_context_summary_maps_the_buurt_row():
    client = AsyncMock()
    client.rpc.return_value = [{
        "buurt_code": "BU05990110", "buurt_name": "Stadsdriehoek", "wijk_code": "WK059901",
        "gemeente_code": "GM0599", "gemeente_name": "Rotterdam",
        "population_density": 9876.0, "dist_green_km": 0.4, "dist_park_km": 0.6,
        "dist_water_km": 0.1, "good_health_pct": 71.0, "overweight_pct": 44.0,
        "leefbaarometer_fysiek": -0.05, "woz_value": 310.0, "avg_income": 32.5,
        "match": "contains",
    }]
    result = await catalog_tools.get_context_summary(client, 51.92, 4.48)
    client.rpc.assert_awaited_once_with("mcp_context_at", params={"p_lat": 51.92, "p_lon": 4.48})
    client.get.assert_not_called()
    assert result.buurt_code == "BU05990110"
    assert result.gemeente_name == "Rotterdam"
    assert result.dist_water_km == pytest.approx(0.1)


@pytest.mark.asyncio
async def test_context_summary_outside_any_buurt_is_empty():
    client = AsyncMock()
    client.rpc.return_value = []
    result = await catalog_tools.get_context_summary(client, 52.75, 5.4)  # IJsselmeer
    assert result.buurt_code is None
    assert result.gemeente_code is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("lat", "lon", "hint"), [
    (54.5, 3.0, "Use a point in the Netherlands"),  # North Sea
    (48.85, 2.35, "Use a point in the Netherlands"),  # Paris
    (4.47, 51.92, "try lat=51.92, lon=4.47"),  # Rotterdam, swapped
])
async def test_context_summary_outside_the_netherlands(lat: float, lon: float, hint: str):
    client = AsyncMock()
    with pytest.raises(ToolError, match="outside_coverage") as exc:
        await catalog_tools.get_context_summary(client, lat, lon)
    assert hint in str(exc.value)
    client.rpc.assert_not_called()


@pytest.mark.asyncio
async def test_context_summary_rejects_impossible_coordinates():
    client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_coordinates"):
        await catalog_tools.get_context_summary(client, 95.0, 4.48)
    client.rpc.assert_not_called()


# -- last_updated: the newest change among the rows behind an answer -------------------
# claude.ai pointed out on 2026-12-08 that rank_measures said last_updated: null, so the
# freshness of a ranking could not be judged.


def test_latest_picks_the_newest_and_skips_what_is_not_a_date():
    assert catalog_tools._latest([None, "", "garbage", 7, "2026-11-01T10:00:00Z",
                                  "2026-11-20T09:00:00.123456+00:00", "2026-11-03"]) == \
        "2026-11-20T09:00:00.123456+00:00"
    assert catalog_tools._latest(["2026-11-20T12:00:00+02:00", "2026-11-20T11:00:00+00:00"]) == \
        "2026-11-20T11:00:00+00:00"  # compared as moments, not as text
    assert catalog_tools._latest([None, "x"]) is None


@pytest.mark.asyncio
async def test_rank_measures_is_dated_by_measures_scores_and_costs():
    client = AsyncMock()
    client.rpc.return_value = [{"cbs_code": "GM0599", "name": "Rotterdam"}]

    async def get(table: str, **kwargs):  # type: ignore[no-untyped-def]
        if table == "policy_profiles":
            return [{"id": 1, "name": "Balanced", "policy_weights": [{"goal": "flood", "weight": 1}]}]
        if table == "bgi_measures":
            assert "updated_at" in kwargs["params"]["select"]
            return [
                {"id": "a", "name": "A", "category": "biodiversity", "updated_at": "2026-10-01T00:00:00+00:00",
                 "bgi_measure_scores": [{"goal": "flood", "score": 50, "updated_at": "2026-11-15T00:00:00+00:00"}],
                 "measure_costs": [{"cost_type": "capex", "value_typical": 40, "updated_at": "2026-11-01T00:00:00+00:00"}]},
                {"id": "b", "name": "B", "category": "heat_mitigation", "updated_at": "2026-11-02T00:00:00+00:00",
                 "bgi_measure_scores": [], "measure_costs": []},
            ]
        return []

    client.get.side_effect = get
    result = await catalog_tools.rank_measures(client, "GM0599", limit=1)
    assert len(result.measures) == 1
    assert result.last_updated == "2026-11-15T00:00:00+00:00"  # a score, of all ranked measures


@pytest.mark.asyncio
async def test_detail_and_compare_are_dated_by_their_rows():
    async def get(table, *, schema="bgi_catalog", params=None):
        if table == "bgi_measures":
            slug = params.get("slug", "").removeprefix("eq.")
            return [{"id": f"id-{slug}", "name": slug, "slug": slug, "category": "biodiversity",
                     "updated_at": "2026-10-01T00:00:00+00:00",
                     "bgi_measure_scores": [{"goal": "heat", "score": 3, "updated_at": None}]}]
        if table == "measure_costs":
            stamp = "2026-11-30T00:00:00+00:00" if params["measure_id"] == "eq.id-b" else "2026-11-01T00:00:00+00:00"
            return [{"cost_type": "capex", "value_typical": 10, "updated_at": stamp}]
        return []

    client = AsyncMock()
    client.get.side_effect = get
    detail = await catalog_tools.get_measure_detail(client, "a")
    assert detail.last_updated == "2026-11-01T00:00:00+00:00"
    compared = await catalog_tools.compare_measures(client, ["a", "b"])
    assert compared.last_updated == "2026-11-30T00:00:00+00:00"


@pytest.mark.asyncio
async def test_policy_requirements_are_dated_by_extraction():
    client = AsyncMock()
    client.get.return_value = [
        {"requirement_type": "subsidy", "requirement_text": "t", "document_title": "d", "document_date": "2024-01-01",
         "extracted_at": "2026-11-12T08:00:00+00:00", "bgi_measures": None},
        {"requirement_type": "norm", "requirement_text": "u", "document_title": "d", "document_date": "2025-01-01",
         "extracted_at": "2026-11-13T08:00:00+00:00", "bgi_measures": None},
    ]
    result = await catalog_tools.get_policy_requirements(client, "GM0599")
    assert result.last_updated == "2026-11-13T08:00:00+00:00"


# -- rank-v2 wiring (mcp_server/ranking.py does the arithmetic; tests/test_mcp_ranking.py) ----


def _rank_client(measures: list[dict], weights: dict[str, float] | None = None) -> AsyncMock:
    client = AsyncMock()
    client.rpc.return_value = [{"cbs_code": "GM0344", "name": "Utrecht"}]
    profile = weights or {"heat": 1, "flood": 1, "drought": 1, "biodiversity": 1, "cost": 1}

    async def get(table: str, **kwargs):  # type: ignore[no-untyped-def]
        if table == "policy_profiles":
            return [{"id": 1, "name": "Balanced",
                     "policy_weights": [{"goal": g, "weight": w} for g, w in profile.items()]}]
        if table == "bgi_measures":
            return measures
        return []

    client.get.side_effect = get
    return client


def _full_scores(value: int = 50) -> list[dict]:
    return [{"goal": g, "score": value} for g in ("heat", "flood", "drought", "biodiversity")]


def _m2_costs(capex: float, opex: float) -> list[dict]:
    return [
        {"cost_type": "capex", "value_typical": capex, "unit_basis": "per_m2", "currency": "EUR",
         "price_year": 2025, "region": "NL"},
        {"cost_type": "opex_annual", "value_typical": opex, "unit_basis": "per_m2", "currency": "EUR",
         "price_year": 2025, "region": "NL"},
    ]


@pytest.mark.asyncio
async def test_rank_measures_orders_every_read_and_selects_the_cost_columns():
    """fails_when=PostgREST's undefined row order decides which of two capex rows wins."""
    client = _rank_client([])
    await catalog_tools.rank_measures(client, "GM0344")
    params = next(c.kwargs["params"] for c in client.get.call_args_list if c.args[0] == "bgi_measures")
    assert params["order"].startswith("slug.asc")
    assert params["measure_costs.order"].startswith("cost_type.asc,unit_basis.asc,price_year.desc.nullslast")
    assert params["bgi_measure_scores.order"].startswith("goal.asc")
    for column in ("unit_basis", "currency", "price_year", "region"):
        assert column in params["select"]
    assert "geometry_template" in params["select"]


@pytest.mark.asyncio
async def test_rank_measures_explains_each_score_and_declares_its_limits():
    client = _rank_client([
        {"id": "a", "name": "A", "slug": "a", "category": "biodiversity",
         "bgi_measure_scores": _full_scores(60), "measure_costs": _m2_costs(100, 6)},
        {"id": "b", "name": "B", "slug": "b", "category": "biodiversity",
         "bgi_measure_scores": [{"goal": "heat", "score": 90}], "measure_costs": []},
    ])
    result = await catalog_tools.rank_measures(client, "GM0344")
    assert [m.slug for m in result.measures] == ["a"]
    assert [i.slug for i in result.insufficient_data] == ["b"]
    a = result.measures[0]
    assert abs(sum(c.contribution for c in a.contributions) - a.final_score) <= 0.5
    assert a.feasibility == "not_evaluated"
    assert a.cost.comparable and a.cost.unit_basis == "per_m2" and a.cost.ten_year_cost_per_m2 == 160
    assert a.score_range[0] < a.final_score < a.score_range[1]
    assert result.context_used.municipality_policy == "not_used"
    assert result.context_used.site == "not_evaluated"
    assert any("same for every municipality" in c for c in result.caveats)
    assert result.weights["cost"].weight == pytest.approx(0.2)


@pytest.mark.asyncio
async def test_a_tree_shows_the_owners_prices_per_setting_and_stays_ranked():
    """Owner decision 2026-12-10: the 12-06 tree prices (5,655 paved / 900 green), not the
    stale EUR 500 measure_costs row; no invented m2 conversion; still ranked."""
    client = _rank_client([
        {"id": "t", "name": "Street Trees", "slug": "street-trees-large-canopy", "category": "heat_mitigation",
         "geometry_template": {"per_unit": True, "unit_prices": {"paved": {"capex": 5655, "opex": 50},
                                                                 "green": {"capex": 900, "opex": 50}}},
         "bgi_measure_scores": _full_scores(40),
         "measure_costs": [{"cost_type": "capex", "value_typical": 500, "unit_basis": "per_unit",
                            "currency": "EUR", "price_year": 2025, "region": "NL"}]},
    ])
    result = await catalog_tools.rank_measures(client, "GM0344")
    tree = result.measures[0]
    assert tree.cost.comparable is False and tree.cost.price_source == "unit_prices"
    assert tree.cost.capex_typical is None  # the EUR 500 per_unit row is not shown as the price
    assert {(p.label, p.capex, p.opex) for p in tree.cost.prices} == {("paved", 5655, 50), ("green", 900, 50)}
    cost = next(c for c in tree.contributions if c.criterion == "cost")
    assert cost.imputed and cost.value > 0
