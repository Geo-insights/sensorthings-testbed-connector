"""BGI catalog tools: PostgREST filter safety, goal ordering, input checks, policy lookup.

From Iust's MCP test report (2026-12-04): keyword="zzqq" found nothing while
keyword="zzqq,slug.neq.x" found 30 measures (the keyword went unquoted into an
``or=(...)`` logic tree, so a caller could add filter conditions); goal=heat
returned measures scoring 39 while two roofs score 65 (the limit cut by completeness
before the goal sort); goal="xyz", duplicate slugs and unknown slugs passed silently.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_server import catalog_tools, ranking
from mcp_server.catalog_schemas import APPLIES_TO, ContextSummary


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


# -- search_bgi_measures: category ------------------------------------------


@pytest.mark.asyncio
async def test_permeable_surfaces_is_a_category_filter():
    """fails_when=permeable_surfaces is refused or dropped (fix 15, owner 2026-12-17: migration 088
    moves grass pavers, permeable parking and permeable paving out of surface_water)."""
    client = AsyncMock()
    client.get.return_value = [{**_measure(1), "slug": "permeable-pavement", "category": "permeable_surfaces"}]
    result = await catalog_tools.search_bgi_measures(client, category="permeable_surfaces")
    assert client.get.call_args.kwargs["params"]["category"] == "eq.permeable_surfaces"
    assert [(m.slug, m.category) for m in result.measures] == [("permeable-pavement", "permeable_surfaces")]


@pytest.mark.asyncio
async def test_unknown_category_is_an_error_that_lists_permeable_surfaces():
    client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_category") as exc:
        await catalog_tools.search_bgi_measures(client, category="permeable_paving")
    assert "permeable_surfaces" in str(exc.value)
    client.get.assert_not_called()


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
async def test_a_rule_says_what_it_is_about():
    """Owner decision 2026-12-12: a condition of a whole scheme carries its own label."""
    client = AsyncMock()
    client.get.return_value = [
        _policy_row("Minimaal 5 jaar in stand", "Blue roof", applies_to="whole_scheme", activity="Verplichtingen"),
        _policy_row("Minimaal 5 jaar in stand", "Rain garden", applies_to="whole_scheme", activity="Verplichtingen"),
        _policy_row("Groene erfafscheiding", "Rain garden", applies_to="other_activity", activity="Erfafscheiding"),
        _policy_row("Groene erfafscheiding", "Blue roof", applies_to="other_activity", activity="Erfafscheiding"),
        _policy_row("Groen dak", "Blue roof", applies_to="measures"),
        _policy_row("Nieuwe regel", "Blue roof", applies_to=None),
        _policy_row("Onbekend label", "Blue roof", applies_to="something_new"),
    ]
    rules = {r.requirement_text: r for r in
             (await catalog_tools.get_policy_requirements(client, "GM0599")).requirements}
    scheme = rules["Minimaal 5 jaar in stand"]
    assert (scheme.applies_to, scheme.activity) == ("whole_scheme", "Verplichtingen")
    assert scheme.measure_names == ["Blue roof", "Rain garden"]
    # No rule for a measure, so it names none, although the table keeps its links.
    fence = rules["Groene erfafscheiding"]
    assert (fence.applies_to, fence.measure_name, fence.measure_names) == ("other_activity", None, [])
    assert rules["Groen dak"].applies_to == "measures"
    assert rules["Nieuwe regel"].applies_to is None and rules["Onbekend label"].applies_to is None


@pytest.mark.asyncio
async def test_a_rule_about_something_else_is_not_given_for_a_measure():
    client = AsyncMock()
    client.get.return_value = [
        _policy_row("Groene erfafscheiding", "Rain garden", applies_to="other_activity", activity="Erfafscheiding"),
        _policy_row("Regentuin", "Rain garden", applies_to="measures"),
        _policy_row("Minimaal 5 jaar in stand", "Rain garden", applies_to="whole_scheme", activity="Verplichtingen"),
    ]
    result = await catalog_tools.get_policy_requirements(client, "GM0599", "rain-garden")
    assert sorted(r.requirement_text for r in result.requirements) == ["Minimaal 5 jaar in stand", "Regentuin"]
    assert result.count == 2


def _expired_query(params: dict) -> bool:
    return str(params.get("valid_until", "")).startswith("lt.")


def _policy_client(main_rows: list[dict], expired_rows: list[dict]) -> AsyncMock:
    """A fake that answers the main query and the separate expired-rules query apart."""
    async def get(table, *, schema="bgi_catalog", params=None):
        return expired_rows if _expired_query(params or {}) else main_rows

    client = AsyncMock()
    client.get.side_effect = get
    return client


_CEILING = "Subsidieplafond 2021/2022 bedraagt EUR 500.000"


@pytest.mark.asyncio
async def test_rules_of_a_document_with_an_expired_rule_are_possibly_expired():
    """A 2021/2022 subsidy ceiling had expired, the scheme's other rules (no end date) looked open."""
    rows = [_policy_row(_CEILING, None, valid_until="2022-12-31", applies_to="whole_scheme"),
            _policy_row("Subsidie groen dak EUR 30/m2", "Extensive green roof"),
            _policy_row("Eigen regel", "Green roof", source_url="https://example.test/gmb-2024-9",
                        document_title="Andere regeling")]
    result = await catalog_tools.get_policy_requirements(_policy_client(rows, rows[:1]), "GM0599")
    rules = {r.requirement_text: r for r in result.requirements}
    roof = rules["Subsidie groen dak EUR 30/m2"]
    assert roof.validity == "unknown"  # never set to expired: it has no end date of its own
    assert roof.validity_warning is not None
    assert "possibly expired" in roof.validity_warning.lower()
    assert "2022-12-31" in roof.validity_warning and "Subsidieplafond" in roof.validity_warning
    assert rules[_CEILING].validity == "expired" and rules[_CEILING].validity_warning is None
    assert rules["Eigen regel"].validity_warning is None  # another document


@pytest.mark.asyncio
async def test_the_warning_holds_when_the_expired_rule_is_filtered_out_of_the_answer():
    """Asked for one measure, the expired ceiling (linked to no or another measure) is not in the
    main read: the warning comes from the separate read of the municipality's expired rules."""
    roof = _policy_row("Subsidie groen dak EUR 30/m2", "Extensive green roof")
    ceiling = _policy_row(_CEILING, None, valid_until="2022-12-31")
    client = _policy_client([roof], [ceiling])
    result = await catalog_tools.get_policy_requirements(client, "GM0599", "extensive-green-roof",
                                                         issuer="gemeente", limit=1)
    (rule,) = result.requirements
    assert rule.validity == "unknown" and rule.validity_warning is not None
    assert "2022-12-31" in rule.validity_warning
    expired_params = next(c.kwargs["params"] for c in client.get.call_args_list
                          if _expired_query(c.kwargs["params"]))
    # The expired read is not narrowed by measure, issuer or applies_to.
    assert expired_params["gemeente_code"] == "eq.GM0599"
    assert not any(k.startswith("bgi_measures") for k in expired_params)
    assert "or" not in expired_params and "!inner" not in expired_params["select"]


@pytest.mark.asyncio
async def test_valid_and_dated_rules_get_no_warning():
    rows = [_policy_row(_CEILING, None, valid_until="2022-12-31"),
            _policy_row("Loopt nog", "Green roof", valid_until="2999-01-01")]
    result = await catalog_tools.get_policy_requirements(_policy_client(rows, rows[:1]), "GM0599")
    assert all(r.validity_warning is None for r in result.requirements)


@pytest.mark.asyncio
async def test_a_failing_expired_read_leaves_the_answer_as_it_was():
    """Before mcp_04 there is no valid_until column: that filter is a 400, not a failed call."""
    import httpx
    roof = _policy_row("Subsidie groen dak", "Extensive green roof")

    async def get(table, *, schema="bgi_catalog", params=None):
        if _expired_query(params or {}):
            request = httpx.Request("GET", "https://example.test")
            raise httpx.HTTPStatusError("400", request=request, response=httpx.Response(400, request=request))
        return [roof]

    client = AsyncMock()
    client.get.side_effect = get
    result = await catalog_tools.get_policy_requirements(client, "GM0599")
    assert result.requirements[0].validity_warning is None
    # ... but the answer says the check did not run, so no rule looks checked and open.
    assert result.validity_note is not None and "not checked" in result.validity_note.lower()


@pytest.mark.asyncio
async def test_a_checked_answer_has_no_validity_note():
    rows = [_policy_row(_CEILING, None, valid_until="2022-12-31"), _policy_row("Subsidie groen dak", "Green roof")]
    result = await catalog_tools.get_policy_requirements(_policy_client(rows, rows[:1]), "GM0599")
    assert result.validity_note is None


_PUB = "https://zoek.officielebekendmakingen.nl/gmb-2024-170067"


@pytest.mark.asyncio
async def test_the_same_publication_number_is_the_same_document():
    """Rows of one document with a different title or URL form (.html, .pdf) are one document."""
    ceiling = _policy_row(_CEILING, None, valid_until="2022-12-31", source_url=f"{_PUB}.pdf",
                          document_title="Subsidieregeling (geconsolideerd)")
    roof = _policy_row("Subsidie groen dak", "Green roof", source_url=f"{_PUB}.html",
                       document_title="Subsidieregeling Duurzaam Dak", document_date="2024-03-01")
    result = await catalog_tools.get_policy_requirements(_policy_client([ceiling, roof], [ceiling]), "GM0599")
    rules = {r.requirement_text: r for r in result.requirements}
    assert rules["Subsidie groen dak"].validity_warning is not None


@pytest.mark.asyncio
async def test_another_publication_number_is_another_document():
    """Same title and date, but another publication: not the same document."""
    ceiling = _policy_row(_CEILING, None, valid_until="2022-12-31",
                          source_url="https://zoek.officielebekendmakingen.nl/gmb-2021-1.html")
    roof = _policy_row("Subsidie groen dak", "Green roof",
                       source_url="https://zoek.officielebekendmakingen.nl/gmb-2021-2.html")
    result = await catalog_tools.get_policy_requirements(_policy_client([ceiling, roof], [ceiling]), "GM0599")
    rules = {r.requirement_text: r for r in result.requirements}
    assert rules["Subsidie groen dak"].validity_warning is None


@pytest.mark.asyncio
async def test_without_a_publication_number_title_date_and_url_decide():
    ceiling = _policy_row(_CEILING, None, valid_until="2022-12-31", source_url="https://example.test/regeling.pdf")
    roof = _policy_row("Subsidie groen dak", "Green roof", source_url="https://example.test/regeling.pdf")
    other = _policy_row("Andere", "Green roof", source_url="https://example.test/andere.pdf")
    result = await catalog_tools.get_policy_requirements(_policy_client([ceiling, roof, other], [ceiling]), "GM0599")
    rules = {r.requirement_text: r for r in result.requirements}
    assert rules["Subsidie groen dak"].validity_warning is not None
    assert rules["Andere"].validity_warning is None


_WATERPLAN = "periode in de titel: Stedelijk Waterplan 2019-2023"


def _failing_expired_read(main_rows: list[dict]) -> AsyncMock:
    """A fake whose expired-rules read fails (as before mcp_04), so only a rule's own evidence counts."""
    import httpx

    async def get(table, *, schema="bgi_catalog", params=None):
        if _expired_query(params or {}):
            request = httpx.Request("GET", "https://example.test")
            raise httpx.HTTPStatusError("400", request=request, response=httpx.Response(400, request=request))
        return main_rows

    client = AsyncMock()
    client.get.side_effect = get
    return client


@pytest.mark.asyncio
async def test_a_rule_whose_title_period_has_passed_is_probably_expired():
    """Iust 2026-12-24: a plan for 2019-2023 still looked open. Without a proven end the scope review
    stores the first day after the period (probably_ended_from) and where it comes from."""
    rows = [_policy_row("Afkoppelen bij herinrichting", "Wadi", valid_until=None,
                        probably_ended_from="2024-01-01", validity_source=_WATERPLAN)]
    result = await catalog_tools.get_policy_requirements(_failing_expired_read(rows), "GM0758")
    (rule,) = result.requirements
    assert rule.validity == "unknown"  # a guess is never an end date
    assert rule.valid_until is None
    assert rule.probably_ended_from == "2024-01-01" and rule.validity_source == _WATERPLAN
    assert rule.validity_warning is not None
    assert rule.validity_warning.startswith("Probably expired since 2024-01-01")
    assert "Stedelijk Waterplan 2019-2023" in rule.validity_warning
    # Its own evidence needs no sibling check, so a failing one leaves nothing unchecked.
    assert result.validity_note is None


@pytest.mark.asyncio
async def test_a_period_that_has_not_passed_gives_no_warning_yet():
    rows = [_policy_row("Afkoppelen bij herinrichting", "Wadi", probably_ended_from="2999-01-01",
                        validity_source="periode in de titel: Programma 2022-2998")]
    result = await catalog_tools.get_policy_requirements(_policy_client(rows, []), "GM0758")
    (rule,) = result.requirements
    assert rule.validity == "unknown" and rule.validity_warning is None
    assert rule.probably_ended_from == "2999-01-01"  # shown, so the period can be named


@pytest.mark.asyncio
async def test_a_proven_end_wins_over_a_probable_one_and_names_its_source():
    rows = [_policy_row("Loopt nog", "Green roof", valid_until="2999-12-31", probably_ended_from="2024-01-01",
                        validity_source="CVDR1_2: vervalt per 3000-01-01 (CVDR)"),
            _policy_row("Afgelopen", "Green roof", valid_until="2022-12-31", probably_ended_from="2020-01-01",
                        validity_source="CVDR1_2: vervalt per 2023-01-01 (CVDR)",
                        source_url="https://example.test/gmb-2021-7")]
    result = await catalog_tools.get_policy_requirements(_policy_client(rows, rows[1:]), "GM0599")
    rules = {r.requirement_text: r for r in result.requirements}
    assert rules["Loopt nog"].validity == "valid" and rules["Loopt nog"].probably_ended_from is None
    assert rules["Afgelopen"].validity == "expired" and rules["Afgelopen"].probably_ended_from is None
    assert all(r.validity_warning is None for r in result.requirements)
    assert rules["Loopt nog"].validity_source == "CVDR1_2: vervalt per 3000-01-01 (CVDR)"


@pytest.mark.asyncio
async def test_a_rule_s_own_end_does_not_make_the_rest_of_its_document_possibly_expired():
    """A later version dropped one sentence and the regulation went on: its other rules hold."""
    dropped = _policy_row("Oude zin", None, valid_until="2022-11-11",
                          validity_source=f"{catalog_tools.RULE_ONLY_END}CVDR683388_2, in werking 2022-11-12 (CVDR)")
    roof = _policy_row("Subsidie groen dak", "Green roof", validity_source=None)
    client = _policy_client([dropped, roof], [dropped])
    result = await catalog_tools.get_policy_requirements(client, "GM0599")
    rules = {r.requirement_text: r for r in result.requirements}
    assert rules["Oude zin"].validity == "expired"
    assert rules["Subsidie groen dak"].validity_warning is None
    expired_params = next(c.kwargs["params"] for c in client.get.call_args_list
                          if _expired_query(c.kwargs["params"]))
    assert expired_params["select"].endswith(",validity_source")
    assert expired_params["or"] == '(validity_source.is.null,validity_source.not.like."tekst niet meer in *")'


@pytest.mark.asyncio
async def test_an_end_of_the_whole_regulation_still_warns_the_rest_of_its_document():
    ended = _policy_row(_CEILING, None, valid_until="2022-12-31",
                        validity_source="CVDR1_2: vervalt per 2023-01-01 (CVDR)")
    roof = _policy_row("Subsidie groen dak", "Green roof", validity_source=None)
    result = await catalog_tools.get_policy_requirements(_policy_client([ended, roof], [ended]), "GM0599")
    rules = {r.requirement_text: r for r in result.requirements}
    assert "possibly expired" in (rules["Subsidie groen dak"].validity_warning or "").lower()


@pytest.mark.asyncio
async def test_before_the_scope_review_the_expired_read_does_not_ask_for_validity_source():
    """The column comes with the scope review; asking for it before would turn the read into a 400."""
    rows = [_policy_row(_CEILING, None, valid_until="2022-12-31"), _policy_row("Subsidie groen dak", "Green roof")]
    client = _policy_client(rows, rows[:1])
    result = await catalog_tools.get_policy_requirements(client, "GM0599")
    expired_params = next(c.kwargs["params"] for c in client.get.call_args_list
                          if _expired_query(c.kwargs["params"]))
    assert "validity_source" not in expired_params["select"] and "or" not in expired_params
    rules = {r.requirement_text: r for r in result.requirements}
    assert rules["Subsidie groen dak"].validity_warning is not None  # #94's warning as it was


@pytest.mark.asyncio
async def test_a_rule_s_own_probable_end_wins_over_a_sibling_s_end():
    ceiling = _policy_row(_CEILING, None, valid_until="2022-12-31", validity_source="CVDR1_2: vervalt per 2023-01-01 (CVDR)")
    roof = _policy_row("Subsidie groen dak", "Green roof", probably_ended_from="2024-01-01", validity_source=_WATERPLAN)
    result = await catalog_tools.get_policy_requirements(_policy_client([ceiling, roof], [ceiling]), "GM0599")
    rules = {r.requirement_text: r for r in result.requirements}
    assert (rules["Subsidie groen dak"].validity_warning or "").startswith("Probably expired since 2024-01-01")


@pytest.mark.asyncio
async def test_an_unreadable_probable_end_is_ignored():
    rows = [_policy_row("Subsidie groen dak", "Green roof", probably_ended_from="ooit", validity_source="x")]
    result = await catalog_tools.get_policy_requirements(_policy_client(rows, []), "GM0599")
    (rule,) = result.requirements
    assert rule.probably_ended_from is None and rule.validity_warning is None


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
    lookup = client.rpc.call_args_list[0]
    assert lookup.args == ("mcp_find_municipalities",)
    assert lookup.kwargs["params"]["p_code"] == "GM0599"
    assert lookup.kwargs["params"]["p_limit"] == 1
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
    assert result.methodology_version == "rank-v3"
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


_CONTEXT_FIELDS_GONE = {
    "dist_green_km", "dist_park_km", "dist_water_km", "good_health_pct", "overweight_pct",
    "leefbaarometer_fysiek", "last_updated",
}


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
    assert result.woz_value == 310.0
    # #72: the function still returns these; the server offers none of them
    assert not _CONTEXT_FIELDS_GONE & result.model_dump().keys()
    assert not _CONTEXT_FIELDS_GONE & ContextSummary.model_json_schema()["properties"].keys()


@pytest.mark.asyncio
async def test_context_summary_gives_the_income_unit_and_its_years():
    """avg_income 31.4 came without a unit. CBS 85984NED/85618NED: x 1 000 euro per inhabitant;
    the loader (scripts/build_cbs_buurt_indicators_sql.py) keeps it as is (factor 1.0)."""
    client = AsyncMock()
    client.rpc.return_value = [{"buurt_code": "BU03440123", "gemeente_code": "GM0344", "avg_income": 31.4}]
    result = await catalog_tools.get_context_summary(client, 52.09, 5.10)
    assert result.avg_income == 31.4  # the value is unchanged
    assert result.avg_income_unit == "x 1 000 EUR per inhabitant"
    assert result.avg_income_source is not None
    assert "2023 or 2024" in result.avg_income_source
    assert "85984NED" in result.avg_income_source and "85618NED" in result.avg_income_source


@pytest.mark.asyncio
async def test_context_summary_without_an_income_gives_no_unit():
    client = AsyncMock()
    client.rpc.return_value = [{"buurt_code": "BU03440123", "gemeente_code": "GM0344", "avg_income": None}]
    result = await catalog_tools.get_context_summary(client, 52.09, 5.10)
    assert result.avg_income is None and result.avg_income_unit is None and result.avg_income_source is None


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
async def test_detail_and_compare_quote_one_value_and_count_the_sources():
    """Two sources for one fact: the detail gives one value and keeps the other, compare_measures
    quotes the same one, and evidence_count counts distinct sources (it was always 0)."""
    async def get(table, *, schema="bgi_catalog", params=None):
        if table == "bgi_measures":
            slug = params.get("slug", "").removeprefix("eq.")
            return [{"id": f"id-{slug}", "name": slug, "slug": slug, "category": "biodiversity"}]
        if table == "measure_performance":
            for column in ("conditions", "methodology", "evidence_id", "created_at", "measure_evidence(title,country)"):
                assert column in params["select"]
            base = {"parameter_key": "retention_capacity_mm", "confidence": "medium"}
            return [{**base, "id": "1", "value_typical": 20, "evidence_id": "e1", "measure_evidence": {"country": "NL"}},
                    {**base, "id": "2", "value_typical": 150, "evidence_id": "e2", "conditions": {"region": "US"}}]
        if table == "measure_costs":
            assert "evidence_id" in params["select"]
            return [{"cost_type": "capex", "value_typical": 10, "evidence_id": "e1"}]
        return []

    client = AsyncMock()
    client.get.side_effect = get
    detail = await catalog_tools.get_measure_detail(client, "a")
    assert [(p.value_typical, p.decided_by, len(p.other_values)) for p in detail.performance] == [
        (20, "dutch_source", 1)]
    assert detail.evidence_count == 2
    compared = await catalog_tools.compare_measures(client, ["a", "b"])
    assert [(m.retention_mm, m.ranges) for m in compared.measures] == [(20, {}), (20, {})]


@pytest.mark.asyncio
async def test_compare_shows_a_range_where_the_source_gives_no_single_value():
    """Intensive green roof on production: the source picked gives 127 to 152.4 mm, no typical value."""
    async def get(table, *, schema="bgi_catalog", params=None):
        if table == "bgi_measures":
            slug = params.get("slug", "").removeprefix("eq.")
            return [{"id": f"id-{slug}", "name": slug, "slug": slug, "category": "biodiversity"}]
        if table == "measure_performance" and params["measure_id"] == "eq.id-a":
            base = {"parameter_key": "retention_capacity_mm", "parameter_units": {"unit_symbol": "mm"}}
            return [{**base, "id": "1", "value_typical": 35, "confidence": "medium"},
                    {**base, "id": "2", "value_min": 127, "value_max": 152.4, "confidence": "high"}]
        return []

    client = AsyncMock()
    client.get.side_effect = get
    a, b = (await catalog_tools.compare_measures(client, ["a", "b"])).measures
    assert (a.retention_mm, a.ranges) == (None, {"retention_mm": "127 to 152.4 mm"})
    assert (b.retention_mm, b.ranges) == (None, {})  # no data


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


def _heat_rank_client():
    return _rank_client([
        {"id": "a", "name": "A", "slug": "a", "category": "heat",
         "bgi_measure_scores": _full_scores(60), "measure_costs": _m2_costs(100, 6)},
    ])


@pytest.mark.asyncio
async def test_a_heat_ranking_says_what_heat_measures_and_nothing_is_under_review():
    """measure_miner#37 (2026-12-11): heat is outdoor thermal comfort, no longer under review."""
    result = await catalog_tools.rank_measures(_heat_rank_client(), "GM0344", goal="heat")
    assert any("Heat is outdoor thermal comfort" in c for c in result.caveats)
    assert not any("under review" in c or "too high" in c for c in result.caveats)
    assert not any(c.under_review for m in result.measures for c in m.contributions)
    assert result.scoring.endswith("Criteria under review: none.")


@pytest.mark.asyncio
async def test_a_ranking_that_leans_on_a_criterion_under_review_says_so(monkeypatch: pytest.MonkeyPatch):
    """The mechanism stays for the next criterion under review (heat was one until #37)."""
    monkeypatch.setattr(ranking, "UNDER_REVIEW_CRITERIA", {"heat": "being recomputed"})
    result = await catalog_tools.rank_measures(_heat_rank_client(), "GM0344", goal="heat")
    assert any(c.startswith("This ranking leans on heat, and its scores are under review (being recomputed)")
               for c in result.caveats)
    heat = next(c for c in result.measures[0].contributions if c.criterion == "heat")
    assert heat.under_review and heat.note == "being recomputed"
    assert result.scoring.endswith("Criteria under review: heat.")
    balanced = await catalog_tools.rank_measures(_heat_rank_client(), "GM0344")
    assert not any("leans on" in c for c in balanced.caveats)  # equal weights: heat does not lead
    monkeypatch.setattr(ranking, "UNDER_REVIEW_CRITERIA", {})
    none = await catalog_tools.rank_measures(_heat_rank_client(), "GM0344")
    assert none.scoring.endswith("Criteria under review: none.") and "none today" not in none.scoring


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


# -- issuer_level (connector #65) ----------------------------------------------------


@pytest.mark.parametrize(("identifier", "url", "level"), [
    ("gmb-2024-123456", None, "gemeente"),
    ("prb-2025-19188", "https://zoek.officielebekendmakingen.nl/gmb-2025-1.html", "provincie"),  # identifier wins
    (None, "https://zoek.officielebekendmakingen.nl/prb-2025-19188.html", "provincie"),
    (None, "https://zoek.officielebekendmakingen.nl/wsb-2023-77.html", "waterschap"),
    ("STCRT-2022-1", None, "rijk"),
    ("", "https://example.test/regeling.pdf", "unknown"),
    (None, None, "unknown"),
    ("xgmb-2024-1", "https://example.test/notgmb-2024", "unknown"),
])
def test_issuer_level_comes_from_the_publication_type(identifier, url, level):
    assert catalog_tools.issuer_level(identifier, url) == level


def _issuer_rows() -> list[dict]:
    return [
        _policy_row("Provinciale regel", "Rain Garden", document_identifier="prb-2025-19188",
                    source_url="https://zoek.officielebekendmakingen.nl/prb-2025-19188.html"),
        _policy_row("Eigen regel", "Green Roof", document_identifier="gmb-2024-1",
                    source_url="https://zoek.officielebekendmakingen.nl/gmb-2024-1.html"),
        _policy_row("Onbekend", "Green Roof", source_url="https://example.test/regeling.pdf"),
        _policy_row("Tweede eigen regel", "Green Roof", document_identifier="gmb-2023-9"),
    ]


@pytest.mark.asyncio
async def test_the_municipalitys_own_rules_come_first_and_the_split_is_counted():
    """#65: Utrecht's answer showed a provincial budget line (prb-) as one of the city's rules."""
    client = AsyncMock()
    client.get.return_value = _issuer_rows()
    result = await catalog_tools.get_policy_requirements(client, "GM0344")
    assert [(r.requirement_text, r.issuer_level) for r in result.requirements] == [
        ("Eigen regel", "gemeente"), ("Tweede eigen regel", "gemeente"),
        ("Provinciale regel", "provincie"), ("Onbekend", "unknown")]
    assert result.issuer_counts == {"gemeente": 2, "provincie": 1, "unknown": 1}
    assert result.issuer_level is None
    assert "or" not in client.get.call_args.kwargs["params"]


@pytest.mark.asyncio
async def test_the_issuer_filter_narrows_the_read_and_checks_each_rule():
    client = AsyncMock()
    client.get.return_value = _issuer_rows()  # the fake ignores the filter; the tool re-checks
    result = await catalog_tools.get_policy_requirements(client, "GM0344", issuer="provincie")
    assert [r.requirement_text for r in result.requirements] == ["Provinciale regel"]
    assert result.issuer_counts == {"provincie": 1} and result.issuer_level == "provincie"
    # The first read is the policy read; a second one fetches the expired rules (no "or" there).
    assert client.get.call_args_list[0].kwargs["params"]["or"] == \
        "(issuer_level.eq.provincie,document_identifier.like.prb-*,source_url.like.*/prb-*)"


def test_the_rows_own_issuer_level_wins_over_the_identifier():
    """measure_miner#36 (2026-12-11) gave every policy row an issuer_level column."""
    row = {"issuer_level": "waterschap", "document_identifier": "gmb-2024-1",
           "source_url": "https://zoek.officielebekendmakingen.nl/gmb-2024-1.html"}
    assert catalog_tools.row_issuer_level(row) == "waterschap"
    # "unknown" in the column says nothing: the identifier decides (gmb -> gemeente).
    assert catalog_tools.row_issuer_level({**row, "issuer_level": "unknown"}) == "gemeente"
    assert catalog_tools.row_issuer_level({"issuer_level": "unknown", "document_identifier": "x-1"}) == "unknown"


@pytest.mark.parametrize("stored", [None, "", "unknown", "Gemeentelijk", 3])
def test_without_a_known_issuer_level_the_identifier_decides(stored):
    row = {"document_identifier": "prb-2025-19188", "source_url": None}
    assert catalog_tools.row_issuer_level(row) == "provincie"  # no column at all
    assert catalog_tools.row_issuer_level({**row, "issuer_level": stored}) == "provincie"


@pytest.mark.asyncio
async def test_policy_rows_with_and_without_the_issuer_level_column():
    """The column is used where it is set; rows with it null (or without it) fall back to the prefix,
    so the issuer filter keeps them."""
    rows = [
        # Set by #36 for a document without a publication-type prefix.
        _policy_row("Waterschapskeur", "Rain Garden", issuer_level="waterschap",
                    document_identifier="CVDR123", source_url="https://example.test/keur.pdf"),
        _policy_row("Provinciale regel", "Rain Garden", issuer_level=None, document_identifier="prb-2025-19188"),
        _policy_row("Eigen regel", "Green Roof", issuer_level="gemeente", document_identifier="gmb-2024-1"),
        _policy_row("Oude rij", "Green Roof", document_identifier="wsb-2023-77"),  # no column at all
    ]
    client = AsyncMock()
    client.get.return_value = rows
    result = await catalog_tools.get_policy_requirements(client, "GM0344")
    assert [(r.requirement_text, r.issuer_level) for r in result.requirements] == [
        ("Eigen regel", "gemeente"), ("Provinciale regel", "provincie"),
        ("Waterschapskeur", "waterschap"), ("Oude rij", "waterschap")]
    result = await catalog_tools.get_policy_requirements(client, "GM0344", issuer="waterschap")
    assert [r.requirement_text for r in result.requirements] == ["Waterschapskeur", "Oude rij"]
    # The policy read of this call (the expired-rules read follows it).
    assert client.get.call_args_list[-2].kwargs["params"]["or"] == \
        "(issuer_level.eq.waterschap,document_identifier.like.wsb-*,source_url.like.*/wsb-*)"


@pytest.mark.asyncio
async def test_unknown_issuers_are_filtered_after_the_read():
    client = AsyncMock()
    client.get.return_value = _issuer_rows()
    result = await catalog_tools.get_policy_requirements(client, "GM0344", issuer="unknown")
    assert [r.requirement_text for r in result.requirements] == ["Onbekend"]
    assert "or" not in client.get.call_args.kwargs["params"]


_OB = "https://zoek.officielebekendmakingen.nl"


def _validity_mix() -> tuple[list[dict], list[dict]]:
    """Every validity band, for the municipality and the province, read expired first (as the
    type order delivered Rotterdam's 2020/2021 incentives before its 2024 rules). Main rows and
    the rows the expired-rules read returns."""
    ceiling = _policy_row("A plafond", None, valid_until="2022-12-31", source_url=f"{_OB}/gmb-2021-1.html")
    prov_old = _policy_row("P verlopen", "Rain Garden", valid_until="2023-01-01", source_url=f"{_OB}/prb-2025-5.html")
    rows = [
        ceiling,
        prov_old,
        _policy_row("A dak", "Green Roof", source_url=f"{_OB}/gmb-2021-1.html"),  # possibly expired
        _policy_row("B plan", "Wadi", probably_ended_from="2024-01-01", validity_source=_WATERPLAN,
                    source_url=f"{_OB}/gmb-2024-2.html"),  # probably expired
        _policy_row("C open", "Wadi", source_url=f"{_OB}/gmb-2024-3.html"),  # unknown, no warning
        _policy_row("P geldig", "Rain Garden", valid_until="2999-01-01", source_url=f"{_OB}/prb-2025-5.html"),
        _policy_row("D geldig", "Green Roof", valid_until="2999-01-01", source_url=f"{_OB}/gmb-2025-4.html"),
    ]
    return rows, [ceiling, prov_old]


@pytest.mark.asyncio
async def test_current_rules_come_first_within_each_issuer():
    """Rotterdam 2026-12-26: 15 expired 2021 rules came first. Within an issuer: valid, unknown,
    probably/possibly expired, expired; the municipality's own rules still before the province's."""
    rows, expired = _validity_mix()
    result = await catalog_tools.get_policy_requirements(_policy_client(rows, expired), "GM0599")
    assert [(r.requirement_text, r.issuer_level, r.validity) for r in result.requirements] == [
        ("D geldig", "gemeente", "valid"),
        ("C open", "gemeente", "unknown"),
        ("A dak", "gemeente", "unknown"),    # possibly expired; read before B plan, so first
        ("B plan", "gemeente", "unknown"),   # probably expired
        ("A plafond", "gemeente", "expired"),
        ("P geldig", "provincie", "valid"),
        ("P verlopen", "provincie", "expired"),
    ]
    warned = [r.requirement_text for r in result.requirements if r.validity_warning]
    assert warned == ["A dak", "B plan"]
    assert result.issuer_counts == {"gemeente": 5, "provincie": 2}
    assert (result.truncated, result.expired_left_out) == (False, 0)
    # With measure_slug the same order (the fake ignores the filter; the sort runs after the read).
    by_slug = await catalog_tools.get_policy_requirements(_policy_client(rows, expired), "GM0599",
                                                          measure_slug="green-roof")
    assert [r.requirement_text for r in by_slug.requirements] == [
        r.requirement_text for r in result.requirements]


@pytest.mark.asyncio
async def test_the_limit_cuts_expired_rules_first_and_counts_them():
    rows, expired = _validity_mix()
    result = await catalog_tools.get_policy_requirements(_policy_client(rows, expired), "GM0599", limit=3)
    assert [r.requirement_text for r in result.requirements] == ["D geldig", "C open", "A dak"]
    assert (result.count, result.truncated) == (3, True)
    # B plan (probably expired) is left out too, but has no end date: only the two proven ends count.
    assert result.expired_left_out == 2
    assert result.issuer_counts == {"gemeente": 5, "provincie": 2}  # before limit, as before


@pytest.mark.asyncio
async def test_no_expired_count_when_the_read_was_cut(monkeypatch: pytest.MonkeyPatch):
    """When the row cap cuts the read, rules never read (current ones too) are not counted, so
    expired_left_out is None rather than a count that could say every rule not shown has expired."""
    monkeypatch.setattr(catalog_tools, "_POLICY_ROW_CAP", 3)
    rows, expired = _validity_mix()  # 7 rows: more than the cap
    result = await catalog_tools.get_policy_requirements(_policy_client(rows, expired), "GM0599", limit=1)
    assert (result.count, result.truncated, result.expired_left_out) == (1, True, None)
    # The cap alone, without the limit, also gives None.
    whole = await catalog_tools.get_policy_requirements(_policy_client(rows, expired), "GM0599")
    assert (whole.truncated, whole.expired_left_out) == (True, None)


@pytest.mark.asyncio
async def test_the_issuer_filter_keeps_current_rules_first():
    rows, expired = _validity_mix()
    client = _policy_client(rows, expired)  # the fake ignores the filter; the tool re-checks
    result = await catalog_tools.get_policy_requirements(client, "GM0599", issuer="provincie")
    assert [r.requirement_text for r in result.requirements] == ["P geldig", "P verlopen"]
    assert result.issuer_counts == {"provincie": 2}
    cut = await catalog_tools.get_policy_requirements(client, "GM0599", issuer="provincie", limit=1)
    assert [r.requirement_text for r in cut.requirements] == ["P geldig"]
    assert (cut.truncated, cut.expired_left_out) == (True, 1)


@pytest.mark.asyncio
async def test_within_a_band_the_read_order_by_type_and_newest_document_stays():
    """Rotterdam's rows as read (type, then newest document): the 2024 rules without an end date
    now lead, in their own type order, and the expired rules follow in theirs."""
    def rule(text: str, kind: str, date: str, valid_until: str | None, pub: str) -> dict:
        return _policy_row(text, "Green Roof", valid_until=valid_until, requirement_type=kind,
                           document_date=date, source_url=f"{_OB}/{pub}.html")

    rows = [rule(f"Subsidie {i}", "incentive", "2021-12-29", "2023-06-30", "gmb-2021-479044") for i in range(3)]
    rows += [rule("Subsidie 2020", "incentive", "2020-12-09", "2021-12-31", "gmb-2020-323796"),
             rule("Plicht 2024 a", "mandate", "2024-04-17", None, "gmb-2024-170067"),
             rule("Plicht 2024 b", "mandate", "2024-04-17", None, "gmb-2024-170067"),
             rule("Plicht 2021", "mandate", "2021-12-29", "2023-06-30", "gmb-2021-479044"),
             rule("Advies 2024", "recommendation", "2024-04-17", None, "gmb-2024-170067")]
    expired = [r for r in rows if r.get("valid_until")]
    client = _policy_client(rows, expired)
    result = await catalog_tools.get_policy_requirements(client, "GM0599", limit=5)
    assert [r.requirement_text for r in result.requirements] == [
        "Plicht 2024 a", "Plicht 2024 b", "Advies 2024", "Subsidie 0", "Subsidie 1"]
    assert all(r.validity_warning is None for r in result.requirements[:3])  # another document
    assert (result.truncated, result.expired_left_out) == (True, 3)
    full = await catalog_tools.get_policy_requirements(client, "GM0599", limit=100)
    assert [r.requirement_text for r in full.requirements][3:] == [
        "Subsidie 0", "Subsidie 1", "Subsidie 2", "Subsidie 2020", "Plicht 2021"]
    # The read keeps its type order; current rules go first after it (see catalog_tools).
    assert client.get.call_args_list[0].kwargs["params"]["order"] == "requirement_type,document_date.desc"


def _scoped(text: str, applies_to: str | None, *, valid_until: str | None = "2999-01-01", pub: str = "gmb-2024-1",
            kind: str = "mandate", measure: str | None = "Wadi") -> dict:
    """A rule with its applies_to (None: not reviewed), valid by default, in its own document."""
    extra: dict[str, object] = {"applies_to": applies_to} if applies_to else {}
    return _policy_row(text, measure, valid_until=valid_until, requirement_type=kind,
                       source_url=f"{_OB}/{pub}.html", **extra)


@pytest.mark.asyncio
async def test_within_a_validity_band_rules_about_measures_come_first():
    """Rotterdam 2026-12-26: 8 of its 9 current rules are about other things (maintenance
    standards, budgets) and came before its one rule about a measure. Within an issuer and
    validity band: measures, then whole_scheme and project_type, then not reviewed, then
    other_activity; inside each, the read order (type, newest document) stays."""
    rows = [
        _scoped("Onderhoud 1", "other_activity", kind="incentive"),
        _scoped("Niet beoordeeld", None, kind="incentive"),
        _scoped("Wadi plicht", "measures", kind="incentive"),
        _scoped("Plafond", "whole_scheme"),
        _scoped("Onderhoud 2", "other_activity"),
        _scoped("Soort project", "project_type"),
        _scoped("Dak advies", "measures", kind="recommendation"),
    ]
    result = await catalog_tools.get_policy_requirements(_policy_client(rows, []), "GM0599")
    assert [(r.requirement_text, r.applies_to) for r in result.requirements] == [
        ("Wadi plicht", "measures"), ("Dak advies", "measures"),
        ("Plafond", "whole_scheme"), ("Soort project", "project_type"),
        ("Niet beoordeeld", None),
        ("Onderhoud 1", "other_activity"), ("Onderhoud 2", "other_activity"),
    ]
    assert all(r.validity == "valid" for r in result.requirements)


@pytest.mark.asyncio
async def test_applies_to_never_moves_a_rule_across_validity_bands_or_issuers():
    """A current rule about something else stays ahead of an expired rule about a measure, and the
    municipality's own rules stay ahead of the province's, whatever they are about."""
    expired = [_scoped("Oude wadi", "measures", valid_until="2023-06-30", pub="gmb-2021-9"),
               _scoped("Oude provincie", "measures", valid_until="2023-06-30", pub="prb-2021-8")]
    rows = [
        *expired,
        _scoped("Provincie wadi", "measures", pub="prb-2025-5"),
        _scoped("Begroting", "other_activity", valid_until=None, pub="gmb-2024-170067"),  # unknown
        _scoped("Open wadi", "measures", valid_until=None, pub="gmb-2024-170067"),  # unknown
        _scoped("Onderhoud", "other_activity", pub="gmb-2025-4"),  # valid
        _scoped("Ook verlopen", "measures", valid_until=None, pub="gmb-2021-9"),  # possibly expired
    ]
    result = await catalog_tools.get_policy_requirements(_policy_client(rows, expired), "GM0599")
    assert [(r.requirement_text, r.issuer_level, r.validity, r.applies_to) for r in result.requirements] == [
        ("Onderhoud", "gemeente", "valid", "other_activity"),
        ("Open wadi", "gemeente", "unknown", "measures"),
        ("Begroting", "gemeente", "unknown", "other_activity"),
        ("Ook verlopen", "gemeente", "unknown", "measures"),  # warned: probably/possibly expired band
        ("Oude wadi", "gemeente", "expired", "measures"),
        ("Provincie wadi", "provincie", "valid", "measures"),
        ("Oude provincie", "provincie", "expired", "measures"),
    ]
    assert result.requirements[3].validity_warning is not None
    assert result.issuer_counts == {"gemeente": 5, "provincie": 2}


@pytest.mark.asyncio
async def test_the_limit_cuts_other_activity_rules_before_measure_rules_of_the_same_band():
    """Rotterdam's current rules as read: 6 mandates and 2 recommendations about other things, one
    recommendation about a measure; the expired subsidy rules follow. expired_left_out still counts
    only the expired rules left out."""
    def current(text: str, applies_to: str, kind: str) -> dict:
        return _scoped(text, applies_to, valid_until=None, pub="gmb-2024-170067", kind=kind)

    old = [_scoped(f"Subsidie {i}", "measures", valid_until="2023-06-30", pub="gmb-2021-479044",
                   kind="incentive") for i in range(3)]
    rows = [*old,
            *(current(f"Beheer {i}", "other_activity", "mandate") for i in range(6)),
            current("Oevers", "measures", "recommendation"),
            current("Meten 1", "other_activity", "recommendation"),
            current("Meten 2", "other_activity", "recommendation")]
    client = _policy_client(rows, old)
    result = await catalog_tools.get_policy_requirements(client, "GM0599", limit=3)
    assert [r.requirement_text for r in result.requirements] == ["Oevers", "Beheer 0", "Beheer 1"]
    assert (result.count, result.truncated, result.expired_left_out) == (3, True, 3)
    full = await catalog_tools.get_policy_requirements(client, "GM0599", limit=100)
    assert [r.requirement_text for r in full.requirements] == [
        "Oevers", *(f"Beheer {i}" for i in range(6)), "Meten 1", "Meten 2",
        "Subsidie 0", "Subsidie 1", "Subsidie 2"]
    assert (full.truncated, full.expired_left_out) == (False, 0)
    # The cut falls in the expired band: the same count as before this order.
    cut = await catalog_tools.get_policy_requirements(client, "GM0599", limit=10)
    assert (cut.truncated, cut.expired_left_out) == (True, 2)


@pytest.mark.asyncio
async def test_with_measure_slug_other_activity_rules_stay_out_and_the_rest_keep_the_order():
    rows = [
        _scoped("Onderhoud", "other_activity"),
        _scoped("Niet beoordeeld", None),
        _scoped("Plafond", "whole_scheme"),
        _scoped("Wadi plicht", "measures"),
    ]
    client = _policy_client(rows, [])  # the fake ignores the slug filter; the tool skips other_activity
    result = await catalog_tools.get_policy_requirements(client, "GM0599", measure_slug="wadi")
    assert [r.requirement_text for r in result.requirements] == ["Wadi plicht", "Plafond", "Niet beoordeeld"]
    assert result.issuer_counts == {"gemeente": 3}
    assert (result.truncated, result.expired_left_out) == (False, 0)


def test_every_applies_to_value_has_a_place_in_the_order():
    """A value added to AppliesTo without a rank would raise KeyError in the sort."""
    assert set(catalog_tools._APPLIES_TO_ORDER) == {*APPLIES_TO, None}


@pytest.mark.asyncio
async def test_an_unknown_issuer_level_is_an_error():
    client = AsyncMock()
    with pytest.raises(ToolError, match="invalid_issuer_level"):
        await catalog_tools.get_policy_requirements(client, "GM0344", issuer="europa")
    client.get.assert_not_called()


# -- rank_measures: compact insufficient_data -------------------------------------------


@pytest.mark.asyncio
async def test_unranked_measures_get_one_short_reason_and_a_count():
    client = _rank_client([
        {"id": f"id-{i}", "name": f"M{i}", "slug": f"m{i}", "category": "biodiversity",
         "bgi_measure_scores": [{"goal": "heat", "score": 50}], "measure_costs": []} for i in range(3)
    ])
    result = await catalog_tools.rank_measures(client, "GM0344", limit=1)
    assert result.insufficient_count == 3
    assert result.insufficient_data[0].model_dump() == {
        "slug": "m0", "name": "M0",
        "reason": "no score for flood, drought, biodiversity (25% of the goal weight has real scores)"}


# -- rank_measures: site context (connector #64), information only ------------------------


_UTRECHT = {"cbs_code": "GM0344", "name": "Utrecht"}


def _site(code: str | None = None, *, gemeente: str = "GM0344", **extra: object) -> dict:
    return {"buurt_code": "BU03440123", "buurt_name": "Lombok-West", "gemeente_code": gemeente,
            "gemeente_name": "Utrecht" if gemeente == "GM0344" else "Elders", "address_density": 4517.0,
            "address_density_pct": 96.6, "constraint_code": code, "constraint_label": None, "at_point": None,
            "buurt_share": None, "layer_coverage": None, "source": None, **extra}


def _postgrest_error(status: int, body: dict) -> Exception:
    import httpx

    request = httpx.Request("POST", "http://supabase.test/rest/v1/rpc/mcp_site_context")
    return httpx.HTTPStatusError(str(status), request=request, response=httpx.Response(status, json=body,
                                                                                       request=request))


def _missing_function() -> Exception:
    return _postgrest_error(404, {"code": "PGRST202", "message": "Could not find the function"})


# What PostgREST sends for the errors migration 071 raises on purpose (SQLSTATE as the code).
def _no_such_buurt() -> Exception:
    return _postgrest_error(500, {"code": "P0002", "message": "mcp_site_context: buurt_code BU03449999 does not "
                                  "exist", "details": None, "hint": "Use a current CBS buurt code (2024 boundaries)."})


def _bad_argument() -> Exception:
    return _postgrest_error(400, {"code": "22023", "message": "mcp_site_context: buurt_code BU0363AD01 is not a "
                                  "CBS buurt code", "details": None,
                                  "hint": "A CBS buurt code is BU followed by 8 digits, e.g. BU03440000."})


# bgi_catalog.mcp_site_context_layers() as migration 071 is written: two national layers, shares computed.
_LAYERS_071 = [
    {"constraint_code": "groundwater_protection", "constraint_label": "Groundwater protection area",
     "layer_coverage": "national", "source": "INSPIRE / Provincies (GWBG)",
     "share_computed_at": "2026-12-10T12:00:00+00:00"},
    {"constraint_code": "natura2000", "constraint_label": "Natura 2000 area", "layer_coverage": "national",
     "source": "PDOK (natura2000)", "share_computed_at": "2026-12-10T12:00:00+00:00"},
]


def _sited_client(site_rows: object, rules: list[dict] | None = None, context_at: list[dict] | None = None,
                  layers: object = None, place: object = ()) -> AsyncMock:
    measures = [
        {"id": "a", "name": "Rain garden", "slug": "rain-garden", "category": "water_retention",
         "scale": "site", "urban_form_suitability": "{urban,suburban}",
         "bgi_measure_scores": _full_scores(60), "measure_costs": _m2_costs(100, 6)},
        {"id": "b", "name": "Salt marsh", "slug": "managed-salt-marsh", "category": "biodiversity",
         "scale": "basin", "urban_form_suitability": None,
         "bgi_measure_scores": _full_scores(40), "measure_costs": _m2_costs(50, 1)},
    ]
    client = _rank_client(measures)

    async def rpc(name: str, **kwargs):  # type: ignore[no-untyped-def]
        if name == "mcp_find_municipalities":
            return [_UTRECHT]
        if name == "mcp_context_at":
            return context_at or []
        if name == "mcp_site_context_layers":
            if isinstance(layers, Exception):
                raise layers
            return _LAYERS_071 if layers is None else layers
        if name == "mcp_place_need":
            if isinstance(place, Exception):
                raise place
            return list(place)  # type: ignore[call-overload]
        if isinstance(site_rows, Exception):
            raise site_rows
        return site_rows

    inner_get = client.get.side_effect

    async def get(table: str, **kwargs):  # type: ignore[no-untyped-def]
        if table == "measure_constraints":
            return rules or []
        return await inner_get(table, **kwargs)

    client.rpc.side_effect = rpc
    client.get.side_effect = get
    client.breaker = MagicMock()
    return client


@pytest.mark.asyncio
async def test_a_protected_area_labels_each_measure_and_never_changes_the_order():
    rules = [{"measure_id": "a", "constraint_type_code": "groundwater_protection", "compatibility": "incompatible",
              "explanation": "Infiltration measures are not allowed in groundwater protection zones"}]
    client = _sited_client([_site(), _site("groundwater_protection", at_point=True, buurt_share=0.3,
                                           layer_coverage="national", source="PDOK")], rules)
    plain = await catalog_tools.rank_measures(client, "GM0344")
    sited = await catalog_tools.rank_measures(client, "GM0344", lat=52.0905, lon=5.096)

    assert [(m.slug, m.final_score, m.score_range) for m in sited.measures] == \
        [(m.slug, m.final_score, m.score_range) for m in plain.measures]
    assert sited.context_used.site == "point"
    detail = sited.context_used.site_detail
    assert detail is not None and detail.buurt_code == "BU03440123" and detail.address_density_pct == 96.6
    assert detail.urbanity == "very strongly urban (CBS class 1)"
    assert {layer.code: layer.status for layer in detail.layers} == {
        "natura2000": "not_found", "groundwater_protection": "applies", "monument_zone": "not_evaluated"}

    by_slug = {m.slug: m for m in sited.measures}
    garden, marsh = by_slug["rain-garden"], by_slug["managed-salt-marsh"]
    assert garden.feasibility == marsh.feasibility == "permit_or_assessment_needed"
    assert [(c.code, c.at_point, c.buurt_share, c.compatibility) for c in garden.constraints] == \
        [("groundwater_protection", True, 0.3, "incompatible")]
    assert marsh.constraints[0].compatibility is None  # the catalogue has no rule for it
    assert (garden.urban_form_fit, marsh.urban_form_fit) == ("fits", "unknown")
    assert any("Protected areas and urban form are information only" in c for c in sited.caveats)
    assert any("groundwater protection area" in c and "not that a measure is impossible" in c
               for c in sited.caveats)
    params = next(c.kwargs["params"] for c in client.get.call_args_list if c.args[0] == "measure_constraints")
    assert params["constraint_type_code"] == "in.(groundwater_protection)"
    assert params["order"].startswith("measure_id.asc")
    site_call = next(c for c in client.rpc.call_args_list if c.args[0] == "mcp_site_context")
    assert site_call.kwargs["params"] == {"p_lat": 52.0905, "p_lon": 5.096, "p_buurt_code": None}


@pytest.mark.asyncio
async def test_without_any_applying_layer_no_rules_are_read_and_nothing_is_claimed_clear():
    client = _sited_client([_site()])
    result = await catalog_tools.rank_measures(client, "GM0344", buurt_code="bu03440123")
    assert result.context_used.site == "buurt"
    # No townscape layer is loaded, so "no known constraint" would overclaim.
    assert {m.feasibility for m in result.measures} == {"not_evaluated"}
    caveat = next(c for c in result.caveats if c.startswith("Site check"))
    assert "none of the checked layers (Natura 2000 area, groundwater protection area) applies" in caveat
    assert "Not checked: protected townscape" in caveat and "no national layer is loaded" in caveat
    assert "covers only part of the country" not in caveat  # it is not a partial layer: it is absent
    assert result.context_used.site_detail is not None
    townscape = next(layer for layer in result.context_used.site_detail.layers if layer.code == "monument_zone")
    assert (townscape.coverage, townscape.status) == ("none", "not_evaluated")
    assert all(c.args[0] != "measure_constraints" for c in client.get.call_args_list)
    site_call = next(c for c in client.rpc.call_args_list if c.args[0] == "mcp_site_context")
    assert site_call.kwargs["params"]["p_buurt_code"] == "BU03440123"


@pytest.mark.asyncio
async def test_a_site_in_another_municipality_is_refused():
    client = _sited_client([_site(gemeente="GM0599")])
    with pytest.raises(ToolError, match="location_outside_municipality") as info:
        await catalog_tools.rank_measures(client, "GM0344", lat=51.92, lon=4.47)
    assert "gemeente_code=GM0599" in str(info.value)


@pytest.mark.asyncio
async def test_a_missing_site_function_still_answers_without_the_site():
    """Before the owner runs migration 071, PostgREST answers 404 / PGRST202."""
    client = _sited_client(_missing_function(), context_at=[{"gemeente_code": "GM0344", "gemeente_name": "Utrecht"}])
    result = await catalog_tools.rank_measures(client, "GM0344", lat=52.0905, lon=5.096)
    assert result.context_used.site == "unavailable" and result.context_used.site_detail is None
    assert {m.feasibility for m in result.measures} == {"not_evaluated"}
    assert {m.urban_form_fit for m in result.measures} == {None}
    assert any("not available on this server yet" in c for c in result.caveats)
    assert any("same for every municipality" in c for c in result.caveats)


@pytest.mark.asyncio
async def test_a_missing_site_function_still_refuses_another_municipality():
    point = _sited_client(_missing_function(), context_at=[{"gemeente_code": "GM0599", "gemeente_name": "Rotterdam"}])
    with pytest.raises(ToolError, match="location_outside_municipality"):
        await catalog_tools.rank_measures(point, "GM0344", lat=51.92, lon=4.47)
    buurt = _sited_client(_missing_function())
    with pytest.raises(ToolError, match="location_outside_municipality"):
        await catalog_tools.rank_measures(buurt, "GM0344", buurt_code="BU05990110")


@pytest.mark.asyncio
async def test_other_site_failures_are_not_hidden():
    import httpx

    request = httpx.Request("POST", "http://supabase.test/rest/v1/rpc/mcp_site_context")
    failure = httpx.HTTPStatusError("500", request=request, response=httpx.Response(500, request=request))
    with pytest.raises(httpx.HTTPStatusError):
        await catalog_tools.rank_measures(_sited_client(failure), "GM0344", lat=52.0905, lon=5.096)


@pytest.mark.asyncio
async def test_an_unknown_buurt_is_not_found_and_not_an_outage():
    """071 raises P0002, which PostgREST sends as HTTP 500; it is the database's answer, not a fault."""
    client = _sited_client(_no_such_buurt())
    with pytest.raises(ToolError, match="buurt_not_found") as info:
        await catalog_tools.rank_measures(client, "GM0344", buurt_code="BU03449999")
    body = json.loads(str(info.value))
    assert body["retryable"] is False and "get_context_summary" in body["fix"]
    client.breaker.record_success.assert_called_once()


@pytest.mark.asyncio
async def test_an_unknown_buurt_does_not_open_the_breaker():
    """Through the real client: five mistyped codes in a row leave the catalog open for everyone."""
    import httpx

    from mcp_server.supabase_client import SupabaseReadClient

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/rpc/mcp_find_municipalities"):
            return httpx.Response(200, json=[_UTRECHT])
        if path.endswith("/rpc/mcp_site_context"):
            return httpx.Response(500, json={"code": "P0002", "message": "buurt_code does not exist"})
        return httpx.Response(200, json=[])

    client = SupabaseReadClient(url="http://supabase.test", anon_key="anon", cb_threshold=5, cb_cooldown=300,
                                transport=httpx.MockTransport(handle))
    try:
        for i in range(6):
            with pytest.raises(ToolError, match="buurt_not_found"):
                await catalog_tools.rank_measures(client, "GM0344", buurt_code=f"BU0344990{i}")
        assert client.breaker.failures == 0 and not client.breaker.is_open
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_a_point_without_a_neighbourhood_is_an_error():
    with pytest.raises(ToolError, match="location_not_found"):
        await catalog_tools.rank_measures(_sited_client([]), "GM0344", lat=52.0905, lon=5.096)


@pytest.mark.asyncio
async def test_a_refused_site_argument_is_explained_not_reported_as_a_server_fault():
    client = _sited_client(_bad_argument())
    with pytest.raises(ToolError, match="invalid_site") as info:
        await catalog_tools.rank_measures(client, "GM0344", lat=52.0905, lon=5.096)
    assert "query_rejected" not in str(info.value)


@pytest.mark.asyncio
async def test_layers_the_database_lists_decide_what_was_checked():
    """A townscape layer whitelisted later is picked up without a release; an unknown buurt share is not 'clear'."""
    townscapes = [*_LAYERS_071, {"constraint_code": "monument_zone", "constraint_label": "Protected townscape",
                                 "layer_coverage": "national", "source": "RCE",
                                 "share_computed_at": "2026-12-11T00:00:00+00:00"}]
    point = await catalog_tools.rank_measures(_sited_client([_site()], layers=townscapes), "GM0344",
                                              lat=52.0905, lon=5.096)
    assert {m.feasibility for m in point.measures} == {"no_known_constraint"}

    not_computed = [{**row, "share_computed_at": None} for row in townscapes]
    buurt = await catalog_tools.rank_measures(_sited_client([_site()], layers=not_computed), "GM0344",
                                              buurt_code="BU03440123")
    assert {m.feasibility for m in buurt.measures} == {"not_evaluated"}
    assert any("not computed yet" in c for c in buurt.caveats)

    # Without the layers function (or before 071), the defaults hold: townscapes are not checked.
    fallback = await catalog_tools.rank_measures(_sited_client([_site()], layers=_missing_function()), "GM0344",
                                                 lat=52.0905, lon=5.096)
    assert {m.feasibility for m in fallback.measures} == {"not_evaluated"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("kwargs", "code"), [
    ({"lat": 52.09}, "invalid_site"),
    ({"lon": 5.09}, "invalid_site"),
    ({"lat": 52.09, "lon": 5.09, "buurt_code": "BU03440123"}, "invalid_site"),
    ({"buurt_code": "BU0344"}, "invalid_buurt_code"),
    ({"buurt_code": "BU0344012%"}, "invalid_buurt_code"),
    ({"lat": 48.85, "lon": 2.35}, "outside_coverage"),
    ({"lat": float("nan"), "lon": 5.0}, "invalid_coordinates"),
])
async def test_site_arguments_are_checked_before_any_query(kwargs: dict, code: str):
    client = _sited_client([_site()])
    with pytest.raises(ToolError, match=code):
        await catalog_tools.rank_measures(client, "GM0344", **kwargs)
    client.rpc.assert_not_called()


@pytest.mark.asyncio
async def test_amsterdams_lettered_buurt_codes_are_sent():
    """517 Amsterdam buurten have codes like BU0363AD01; migration 071 accepts them."""
    client = _sited_client([_site(buurt_code="BU0363AD01")])
    result = await catalog_tools.rank_measures(client, "GM0344", buurt_code="BU0363AD01")
    assert result.context_used.site == "buurt"
    site_call = next(c for c in client.rpc.call_args_list if c.args[0] == "mcp_site_context")
    assert site_call.kwargs["params"]["p_buurt_code"] == "BU0363AD01"


# -- rank_measures: the place's own facts (rank-v3, platform migration 074) -----------------


def _need_rows(level: str = "buurt", code: str = "BU03440123", name: str = "Lombok-West",
               **values: tuple[float | None, float | None]) -> list[dict]:
    """What mcp_place_need returns for a hot, sealed buurt; values: indicator -> (value, percentile)."""
    area = {"level": level, "area_code": code, "area_name": name, "gemeente_code": "GM0344",
            "gemeente_name": "Utrecht", "buurt_count": 1 if level == "buurt" else 101, "residents": 5000}
    default: dict[str, tuple[float | None, float | None]] = {
        "pet_mean_c": (39.0, 90.0), "uhi_mean_c": (1.8, 94.0), "sealed_pct": (80.0, 95.0),
        "open_ground_pct": (20.0, 5.0), "paved_pct": (45.0, 85.0), "canopy_pct": (8.0, 30.0),
        "green_pct": (20.0, 6.0), "rain_flooded_buildings_pct": (10.0, 70.0)}
    spread = level == "gemeente"
    return [{**area, "indicator": None}] + [
        {**area, "indicator": k, "label": k, "value": v, "unit": "%", "pct": p,
         "pct_p10": max(0.0, p - 20) if spread and p is not None else None,
         "pct_p90": min(100.0, p + 5) if spread and p is not None else None,
         "source": "Klimaateffectatlas", "licence": "CC BY 4.0", "dataset_version": "v1"}
        for k, (v, p) in {**default, **values}.items()]


_NOTHING_KNOWN: dict[str, tuple[None, None]] = {str(r["indicator"]): (None, None) for r in _need_rows()[1:]}


def _place_call(client: AsyncMock) -> dict:
    return next(c for c in client.rpc.call_args_list if c.args[0] == "mcp_place_need").kwargs["params"]


@pytest.mark.asyncio
async def test_the_place_shapes_the_order_and_every_point_is_shown():
    client = _sited_client([_site()], place=_need_rows())
    result = await catalog_tools.rank_measures(client, "GM0344", buurt_code="BU03440123")
    assert result.context_used.place_need == "used"
    place = result.place
    assert place is not None and (place.level, place.area_code, place.buurt_count) == ("buurt", "BU03440123", None)
    assert place.need["heat"].need == 92.0 and place.need["heat"].multiplier > 1.3
    assert place.need["biodiversity"].need == 70.0  # 100 - the canopy percentile
    assert "green_pct" not in {i.indicator for i in place.indicators}  # no part of the method
    assert place.sources == ["Klimaateffectatlas, CC BY 4.0"]
    weights = result.weights
    assert sum(w.weight for w in weights.values()) == pytest.approx(1, abs=0.001)
    assert weights["heat"].weight > weights["heat"].weight_without_place == 0.2
    assert weights["cost"].need_multiplier == 1 and weights["cost"].weight < 0.2
    assert "for the need of BU03440123" in weights["heat"].source

    garden = next(m for m in result.measures if m.slug == "rain-garden")
    assert garden.place_adjustment is not None
    assert garden.place_adjustment.surface == "open_ground" and garden.place_adjustment.points < 0
    assert sum(c.contribution for c in garden.contributions) + garden.place_adjustment.points == \
        pytest.approx(garden.final_score, abs=0.5)
    assert next(m for m in result.measures if m.slug == "managed-salt-marsh").place_adjustment is None
    assert sorted(m.rank_without_place for m in result.measures) == [1, 2]
    assert any("specific to buurt Lombok-West (BU03440123)" in c for c in result.caveats)
    assert not any("same for every municipality" in c for c in result.caveats)
    assert _place_call(client) == {"p_lat": None, "p_lon": None, "p_buurt_code": "BU03440123",
                                   "p_gemeente_code": None}


@pytest.mark.asyncio
async def test_a_point_is_ranked_for_the_buurt_the_site_check_found():
    """So the protected areas and the local facts in one answer are about the same buurt."""
    client = _sited_client([_site()], place=_need_rows())
    await catalog_tools.rank_measures(client, "GM0344", lat=52.0905, lon=5.096)
    assert _place_call(client)["p_buurt_code"] == "BU03440123" and _place_call(client)["p_lat"] is None


@pytest.mark.asyncio
async def test_without_a_site_the_place_is_the_municipality():
    client = _sited_client([], place=_need_rows("gemeente", "GM0344", "Utrecht"))
    result = await catalog_tools.rank_measures(client, "gm0344")
    assert _place_call(client)["p_gemeente_code"] == "GM0344" and _place_call(client)["p_buurt_code"] is None
    assert result.place is not None and (result.place.level, result.place.buurt_count) == ("gemeente", 101)
    heat = next(i for i in result.place.indicators if i.indicator == "pet_mean_c")
    assert heat.percentile_range == [70.0, 95.0]
    assert any("average resident's surroundings in Utrecht (GM0344)" in c for c in result.caveats)


@pytest.mark.asyncio
@pytest.mark.parametrize("place", [_missing_function(), [], [{"level": "none", "indicator": None}],
                                   _need_rows(**_NOTHING_KNOWN)],
                         ids=["no function yet", "no rows", "no place", "no values"])
async def test_without_place_data_the_order_is_the_national_one_and_says_so(place: object):
    """Also the state between this release and the owner running migration 074."""
    result = await catalog_tools.rank_measures(_sited_client([_site()], place=place), "GM0344",
                                               buurt_code="BU03440123")
    assert result.context_used.place_need == "no_data" and result.place is None
    assert result.measures
    assert all(m.rank == m.rank_without_place and m.final_score == m.final_score_without_place
               and m.place_adjustment is None for m in result.measures)
    assert all(w.need_multiplier == 1 for w in result.weights.values())
    assert any("same for every municipality" in c for c in result.caveats)


@pytest.mark.asyncio
async def test_a_missing_fact_is_named_and_counts_as_the_median():
    place = _need_rows(pet_mean_c=(None, None), uhi_mean_c=(None, None))
    result = await catalog_tools.rank_measures(_sited_client([_site()], place=place), "GM0344",
                                               buurt_code="BU03440123")
    assert result.context_used.place_need == "partly_used" and result.place is not None
    assert result.place.need["heat"].need is None and result.place.need["heat"].multiplier == 1
    assert any("No data here on the need for heat" in c for c in result.caveats)


@pytest.mark.asyncio
async def test_a_failing_place_read_is_an_error_not_another_order():
    """Falling back silently would answer the same question with two different orders."""
    import httpx

    client = _sited_client([_site()], place=_postgrest_error(503, {"message": "unavailable"}))
    with pytest.raises(httpx.HTTPStatusError):
        await catalog_tools.rank_measures(client, "GM0344", buurt_code="BU03440123")


@pytest.mark.asyncio
async def test_rank_without_place_is_the_rank_the_same_call_gives_without_place_data():
    """The client explains the place with these fields, so they must be the real other order."""
    def client(place: object) -> AsyncMock:
        measures = [
            # Close together: the garden leads by its scores, and loses the lead to the surface it needs.
            {"id": "a", "name": "Rain garden", "slug": "rain-garden", "category": "water_retention",
             "bgi_measure_scores": _full_scores(60), "measure_costs": _m2_costs(100, 6)},
            {"id": "b", "name": "Salt marsh", "slug": "managed-salt-marsh", "category": "biodiversity",
             "bgi_measure_scores": _full_scores(58), "measure_costs": _m2_costs(100, 6)},
        ]
        base = _rank_client(measures)

        async def rpc(name: str, **kwargs):  # type: ignore[no-untyped-def]
            if name == "mcp_find_municipalities":
                return [_UTRECHT]
            if isinstance(place, Exception):
                raise place
            return place
        base.rpc.side_effect = rpc
        return base

    here = await catalog_tools.rank_measures(client(_need_rows("gemeente", "GM0344", "Utrecht")), "GM0344")
    plain = await catalog_tools.rank_measures(client(_missing_function()), "GM0344")
    assert [m.slug for m in plain.measures] == ["rain-garden", "managed-salt-marsh"]
    assert [m.slug for m in here.measures] == ["managed-salt-marsh", "rain-garden"]
    assert {m.slug: (m.rank_without_place, m.final_score_without_place) for m in here.measures} == \
        {m.slug: (m.rank, m.final_score) for m in plain.measures}
    assert any(m.final_score != m.final_score_without_place for m in here.measures)


@pytest.mark.asyncio
async def test_a_partly_known_need_says_what_it_rests_on():
    """526 buurten have no cloudburst figure: the answer may not claim that it weighs in."""
    place = _need_rows(rain_flooded_buildings_pct=(None, None))
    result = await catalog_tools.rank_measures(_sited_client([_site()], place=place), "GM0344",
                                               buurt_code="BU03440123")
    assert result.context_used.place_need == "partly_used" and result.place is not None
    assert result.place.need["flood"].based_on == ["sealed_pct"]
    assert result.place.need["flood"].note == "no data here on cloudburst flooding: based on sealed surface alone"
    specific = next(c for c in result.caveats if c.startswith("The order is specific to buurt"))
    assert "its heat, trees and surface weighs in" in specific and "cloudburst" not in specific
    assert any(c.startswith("No data here on cloudburst flooding: the need for flood rests on sealed surface")
               for c in result.caveats)


@pytest.mark.asyncio
async def test_a_municipalitys_figures_are_explained_as_means():
    client = _sited_client([], place=_need_rows("gemeente", "GM0344", "Utrecht"))
    result = await catalog_tools.rank_measures(client, "GM0344")
    garden = next(m for m in result.measures if m.slug == "rain-garden")
    assert garden.place_adjustment is not None
    assert "in the average resident's buurt" in garden.place_adjustment.note
    assert any("not a share of the municipality's whole area" in c for c in result.caveats)
    assert not any("of the residents; it is unknown" in c for c in result.caveats)


@pytest.mark.asyncio
async def test_a_municipality_says_which_fact_is_known_for_part_of_its_residents():
    """Diemen: 4 of its 27 inhabited buurten have no cloudburst figure."""
    rows = _need_rows("gemeente", "GM0384", "Diemen")
    for row in rows[1:]:
        row["residents_covered"] = 0.883 if row["indicator"] == "rain_flooded_buildings_pct" else 1.0
    result = await catalog_tools.rank_measures(_sited_client([], place=rows), "GM0344")
    assert "The figure for cloudburst flooding covers the buurten of 88% of the residents; it is unknown in the " \
        "other buurten." in result.caveats
    assert len([c for c in result.caveats if c.startswith("The figure for")]) == 1


@pytest.mark.asyncio
async def test_the_goal_asked_for_is_not_muted_by_a_low_local_need():
    cool = _need_rows(pet_mean_c=(30.0, 2.0), uhi_mean_c=(0.2, 4.0))
    asked, other = [await catalog_tools.rank_measures(_sited_client([_site()], place=cool), "GM0344", goal=goal,
                                                      buurt_code="BU03440123") for goal in ("heat", None)]
    heat = asked.weights["heat"]
    assert heat.weight >= heat.weight_without_place - 0.0001 and other.weights["heat"].need_multiplier < 0.7
    assert "so that the goal keeps its weight in BU03440123" in heat.source
    assert asked.place is not None and "the goal you asked for" in (asked.place.need["heat"].note or "")
    assert asked.place.need["heat"].multiplier == heat.need_multiplier
    # A goal without need data is held as well.
    dry = await catalog_tools.rank_measures(_sited_client([_site()], place=_need_rows()), "GM0344", goal="drought",
                                            buurt_code="BU03440123")
    drought = dry.weights["drought"]
    assert drought.need_multiplier > 1 and drought.weight >= drought.weight_without_place - 0.0001
