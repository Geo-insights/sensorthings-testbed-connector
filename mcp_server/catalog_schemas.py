"""Pydantic response models for BGI catalog MCP tools."""

from __future__ import annotations

from typing import Literal, get_args

from pydantic import BaseModel, Field

# -- Tier 1 schemas --------------------------------------------------------


class GoalScore(BaseModel):
    goal: str
    score: int
    confidence: str | None = None


class MeasureSummary(BaseModel):
    id: str
    name: str
    name_nl: str | None = None
    slug: str | None = None
    category: str
    scale: str | None = None
    maintenance_level: str | None = None
    data_completeness: float | None = Field(default=None, description="How complete the catalog data for this measure is, in percent (0-100)")
    goal_scores: list[GoalScore] = Field(default_factory=list)
    updated_at: str | None = None


class SearchMeasuresResult(BaseModel):
    measures: list[MeasureSummary]
    count: int
    last_updated: str | None = None


DecidedBy = Literal["single_source", "confidence", "dutch_source", "latest", "median"]


class PerformanceValue(BaseModel):
    """Another sourced value for the same parameter."""

    value_typical: float | None = None
    value_min: float | None = None
    value_max: float | None = None
    confidence: str | None = None
    region: str | None = Field(default=None, description="Where the value was measured or published (NL, US, ...)")
    source: str | None = Field(default=None, description="Title of the source; null when it is not certain")


class PerformanceParam(BaseModel):
    parameter_key: str
    display_name: str | None = None
    value_typical: float | None = Field(
        default=None, description="The value to quote. Null when the source gives only a range: quote value_min and "
                                  "value_max then. Never quote cooling_effect_deg_c_unverified as cooling: its "
                                  "values are too large for outdoor air and no score uses them")
    value_min: float | None = None
    value_max: float | None = None
    unit: str | None = None
    confidence: str | None = Field(
        default=None, description="high, medium, literature_coefficient, low or estimated. A value whose source "
                                  "the catalogue cannot confirm counts as low at most")
    region: str | None = Field(default=None, description="Where the value was measured or published (NL, US, ...)")
    source: str | None = Field(
        default=None, description="Title of the source. Null when the value has several (see other_values) or the "
                                  "catalogue cannot tie it to one for certain: then do not name one")
    decided_by: DecidedBy = Field(
        default="single_source",
        description="Why this value when sources differ: highest confidence, then a Dutch source, then the one "
                    "added to the catalogue last (not the newest publication), then the median of what is left",
    )
    other_values: list[PerformanceValue] = Field(
        default_factory=list,
        description="The other sourced values on record: mention them when they differ much, never average them",
    )


class CostEntry(BaseModel):
    cost_type: str
    value_typical: float | None = None
    value_low: float | None = None
    value_high: float | None = None
    unit_basis: str = Field(default="per_m2", description="per_m2, per_unit, per_linear_m or lump_sum: "
                                                         "compare values only within one unit_basis")
    currency: str = "EUR"
    price_year: int | None = Field(default=None, description="The year the price applies to, when known")
    region: str | None = Field(default=None, description="Where the price comes from (NL, US, ...)")
    confidence: str | None = None


class UnitPrice(BaseModel):
    label: str = Field(description="The setting the price applies to, e.g. paved or green")
    capex: float | None = Field(default=None, description="Build cost per unit")
    opex: float | None = Field(default=None, description="Yearly maintenance cost per unit")
    unit_basis: str = "per_unit"
    currency: str = "EUR"


class CoBenefit(BaseModel):
    benefit_category: str
    impact_level: str
    description: str | None = None


class Constraint(BaseModel):
    constraint_type_code: str
    compatibility: str
    penalty_factor: float | None = None
    explanation: str | None = None


class SiteRequirements(BaseModel):
    min_area_m2: float | None = None
    max_slope_pct: float | None = None
    suitable_soil_types: list[str] | None = None
    max_groundwater_depth_m: float | None = None
    requires_structural_check: bool = False
    min_sun_hours_day: float | None = None
    shade_tolerance: str | None = None


class MeasureDetail(BaseModel):
    id: str
    name: str
    name_nl: str | None = None
    slug: str | None = None
    category: str
    description: str | None = None
    scale: str | None = None
    geometry_type: str | None = None
    maintenance_level: str | None = None
    typical_lifespan_years: int | None = None
    implementation_complexity: str | None = None
    data_completeness: float | None = Field(default=None, description="How complete the catalog data for this measure is, in percent (0-100)")
    wb_nbs_family: str | None = None
    goal_scores: list[GoalScore] = Field(default_factory=list)
    performance: list[PerformanceParam] = Field(default_factory=list)
    costs: list[CostEntry] = Field(default_factory=list)
    co_benefits: list[CoBenefit] = Field(default_factory=list)
    constraints: list[Constraint] = Field(default_factory=list)
    site_requirements: SiteRequirements | None = None
    unit_prices: list[UnitPrice] = Field(
        default_factory=list,
        description="Current price per unit and setting, for measures priced per unit (e.g. a street tree "
                    "in paving or in green). Where present, use these rather than an older per_unit row in costs",
    )
    evidence_count: int = 0
    last_updated: str | None = None


# What a municipal rule is about (measure_policy_context.applies_to; Geo-insights/measure_miner
# reports/policy_scope: looked up per rule in the article of the regulation it stands in).
AppliesTo = Literal["measures", "whole_scheme", "project_type", "other_activity"]
APPLIES_TO: tuple[str, ...] = get_args(AppliesTo)

IssuerLevel = Literal["gemeente", "provincie", "waterschap", "rijk", "unknown"]
ISSUER_LEVELS: tuple[str, ...] = get_args(IssuerLevel)


class PolicyRequirement(BaseModel):
    requirement_type: str
    requirement_text: str
    measure_name: str | None = Field(default=None, description="The first of measure_names")
    measure_names: list[str] = Field(
        default_factory=list,
        description="Every measure this rule is linked to (one rule can cover several measures). Read it with "
                    "applies_to: for whole_scheme and project_type these are the measures the scheme covers, not "
                    "measures the rule is specifically about; empty for other_activity",
    )
    applies_to: AppliesTo | None = Field(
        default=None,
        description=(
            "measures: a rule about the measures in measure_names; whole_scheme: a condition of the whole "
            "subsidy scheme or plan, whatever the measure; project_type: a rule for one kind of project (see "
            "activity); other_activity: about something that is not a measure of this catalogue (see activity), "
            "so never present it as a rule for a measure; null: not reviewed yet, check the source before "
            "you tie it to a measure"
        ),
    )
    activity: str | None = Field(
        default=None, description="What the rule is about according to its article in the source, in Dutch")
    gemeente_name: str
    document_title: str
    document_date: str | None = None
    source_url: str | None = None
    subsidy_amount: float | None = None
    subsidy_unit: str | None = None
    quantitative_value: float | None = None
    quantitative_unit: str | None = None
    valid_until: str | None = Field(default=None, description="Last day the rule or subsidy applies, when known")
    validity: Literal["valid", "expired", "unknown"] = Field(
        default="unknown",
        description=(
            "valid: valid_until is today or later; expired: it has passed; unknown: the source "
            "gives no end date. Do not present an unknown subsidy as open: check the source"
        ),
    )
    probably_ended_from: str | None = Field(
        default=None,
        description=(
            "Set on a rule with validity unknown whose regulation has no proven end but a probable one: "
            "the first day after the period its title names (e.g. Stedelijk Waterplan 2019-2023), or the "
            "day a later version that keeps none of its rules came into force. Once it has passed, "
            "validity_warning says the rule is probably expired; validity_source gives the evidence"
        ),
    )
    validity_source: str | None = Field(
        default=None,
        description=(
            "Where valid_until or probably_ended_from comes from, in Dutch: the article that ends the "
            "regulation (gelezen), its version in the official regulations database (CVDR), a later "
            "version that no longer has this rule's text, or the period in its title. Cite it with the date"
        ),
    )
    validity_warning: str | None = Field(
        default=None,
        description=(
            "Set on a rule with validity unknown that is probably or possibly expired, with the reason. "
            "Probably expired: the period in its regulation's title has passed (probably_ended_from). "
            "Possibly expired: another rule of the same document has expired (e.g. the scheme's subsidy "
            "ceiling for 2021/2022). validity stays unknown, because the rule has no end date of its own. "
            "Mention it whenever you show the rule, and do not present it as open"
        ),
    )
    issuer_level: IssuerLevel = Field(
        default="unknown",
        description=(
            "Who issued the document: the catalogue's own issuer_level, else its official publication "
            "type: gemeente (gmb-, the municipality's own rule), provincie (prb-), waterschap (wsb-), "
            "rijk (stcrt-); unknown when neither says. Present rules of other authorities as such, "
            "not as the municipality's own"
        ),
    )


class PolicyResult(BaseModel):
    gemeente_code: str
    gemeente_name: str
    issuer_level: IssuerLevel | None = Field(default=None, description="The issuer_level filter, as given "
                                                                       "(None: every issuer)")
    requirements: list[PolicyRequirement] = Field(
        description="The municipality's own rules (issuer_level gemeente) first, then those of other "
                    "authorities (provincie, waterschap, rijk, unknown). Within each, current rules first: "
                    "validity valid, then unknown, then unknown with a validity_warning (probably or possibly "
                    "expired), then expired. Within each of those, by applies_to: measures, then whole_scheme "
                    "and project_type, then null (not reviewed), then other_activity; within those, by type and "
                    "newest document first")
    issuer_counts: dict[str, int] = Field(
        default_factory=dict,
        description="Requirements found per issuer_level, before limit: how many are the municipality's own "
                    "(gemeente) and how many come from other authorities")
    count: int
    truncated: bool = Field(
        default=False,
        description="More requirements are on record than were returned: raise limit or filter by measure_slug",
    )
    expired_left_out: int | None = Field(
        default=0,
        description="How many of the requirements left out by limit have expired (validity expired). When it "
                    "equals the number left out (issuer_counts added up, minus count), every rule not shown "
                    "has expired: say so rather than suggest a higher limit for current rules. None when more "
                    "rules are on record than could be read (then the left-out rules are not all known)",
    )
    validity_note: str | None = Field(
        default=None,
        description="Set when the check for possibly expired rules could not run: then a rule with validity "
                    "unknown and no validity_warning may still be possibly expired. Say so")
    last_updated: str | None = None


class MunicipalityInfo(BaseModel):
    cbs_code: str
    name: str
    province: str | None = None
    population: int | None = None
    area_km2: float | None = None


class MunicipalityResult(BaseModel):
    municipalities: list[MunicipalityInfo]
    count: int


# -- Tier 2 schemas --------------------------------------------------------


class CriterionWeight(BaseModel):
    weight: float = Field(description="Share of final_score, after the goal boost and the place's need; all "
                                      "weights sum to 1")
    profile_weight: float = Field(description="The raw weight in the policy profile (policy_weights)")
    boosted: bool = Field(default=False, description="True when the goal argument raised this weight 1.5x")
    source: str = Field(description="Where the weight comes from")
    need_multiplier: float = Field(default=1.0, description="What the place's need did to this weight before "
                                                            "scaling: 0.67 to 1.5; 1 = the median or no data. For the "
                                                            "goal asked for it can be raised so that the goal keeps "
                                                            "its weight (source says so): then it is not the local "
                                                            "need, also for drought, which has no need data. Compare "
                                                            "weight with weight_without_place for the net effect: "
                                                            "with a multiplier above 1 a weight can still fall when "
                                                            "other needs here are higher")
    weight_without_place: float = Field(description="The same weight without the place's need; the goal asked for "
                                                    "never weighs less than this")


class Contribution(BaseModel):
    criterion: str = Field(description="heat, flood, drought, biodiversity or cost")
    weight: float
    value: float = Field(description="The measure's value for this criterion, 0-100 (higher is better; "
                                     "for cost: cheaper)")
    imputed: bool = Field(description="True: the measure has no usable value, so a fixed reference value "
                                      "of the methodology is used. Say so when you present this measure")
    contribution: float = Field(description="weight x value; the contributions plus place_adjustment.points "
                                            "add up to final_score, up to rounding")
    note: str | None = Field(default=None, description="Why the value is imputed, or why it is under review")
    under_review: bool = Field(default=False, description="True: the measure's own score is used, but scores "
                                                          "of this criterion are under review (see note); "
                                                          "say so when you present it")


class RankCost(BaseModel):
    capex_typical: float | None = Field(default=None, description="Build cost, in unit_basis")
    opex_typical: float | None = Field(default=None, description="Yearly maintenance cost, in unit_basis")
    unit_basis: str | None = Field(default=None, description="per_m2, per_unit, per_linear_m or lump_sum")
    currency: str | None = None
    price_year: int | None = None
    region: str | None = None
    comparable: bool = Field(description="True when a per-m2 build and maintenance cost exist, so the cost "
                                         "criterion is this measure's own. False: the price is shown but "
                                         "not compared (no m2 conversion is invented)")
    ten_year_cost_per_m2: float | None = Field(default=None, description="capex + 10 x yearly opex, EUR per m2, "
                                                                         "when comparable")
    price_source: str | None = Field(default=None, description="measure_costs or unit_prices; under_review: "
                                                                 "the recorded prices disagree, none is shown "
                                                                 "as the price (see note)")
    prices: list[UnitPrice] = Field(default_factory=list, description="Price per unit and setting "
                                                                      "(e.g. paved, green), when the "
                                                                      "measure has them")
    note: str | None = None


class PlaceAdjustment(BaseModel):
    """Points a measure loses because the surface it must be built on is scarce at the place."""

    points: float = Field(description="0 or negative, part of final_score; never a reason to drop a measure")
    surface: Literal["paved", "open_ground"] = Field(description="The surface the measure has to be built on")
    share: float = Field(description="That surface as % of the land in the buurt; for a municipality the mean over "
                                     "its buurten weighted by residents, so around the average resident: not the "
                                     "share of the municipality's land, which is often far higher for open ground")
    reference: float = Field(description="The same in the median Dutch buurt; at or above it nothing is deducted")
    note: str


class RankedMeasure(BaseModel):
    rank: int
    tier: int = Field(description="Measures whose score_range overlaps that of the tier's first measure share "
                                  "a tier: present measures within a tier as equally good, not as #1 vs #2")
    measure_id: str
    name: str
    name_nl: str | None = None
    slug: str | None = None
    category: str
    final_score: float = Field(description="Sum of the contributions plus place_adjustment.points, 0-100")
    score_range: list[float] = Field(description="[low, high]: final_score +/- (5 + 30 x (1 - completeness)), "
                                                 "a heuristic band, not a confidence interval")
    completeness: float = Field(description="Share of the weight that rests on the measure's own values (0-1)")
    goal_completeness: float = Field(description="The same share over the goal criteria only; below 0.6 a "
                                                 "measure is listed under insufficient_data instead")
    contributions: list[Contribution]
    place_adjustment: PlaceAdjustment | None = Field(
        default=None, description="None: the measure needs no particular surface, or its share is not known here")
    rank_without_place: int = Field(description="The rank in the order without the place's heat, rain, trees and "
                                                "surface: the difference with rank is what the place did")
    final_score_without_place: float
    weakest_criterion: str = Field(description="The criterion that costs this measure the most points "
                                               "(largest weight x (100 - value))")
    cost: RankCost
    feasibility: Literal["permit_or_assessment_needed", "no_known_constraint", "not_evaluated"] = Field(
        default="not_evaluated",
        description="Information only, never part of the score. permit_or_assessment_needed: a protected area "
                    "applies at the site (see constraints); no_known_constraint: none of the national layers "
                    "applies; not_evaluated: no site was given, or a layer that does not cover the whole "
                    "country found nothing. Cables, space and soil are never checked",
    )
    constraints: list[SiteConstraint] = Field(default_factory=list,
                                              description="The constraint layers that apply at the site")
    urban_form_fit: Literal["fits", "unlikely_fit", "unknown"] | None = Field(
        default=None,
        description="Information only, not a screen: the buurt's density class against the catalogue's "
                    "urban_form_suitability (a heuristic). None: no site was given")
    urban_form_note: str | None = Field(default=None, description="Why urban_form_fit says what it says")
    scale: str | None = Field(default=None, description="Information only: the scale the measure works at")
    urban_form_suitability: str | None = Field(default=None, description="Information only, not used in the score")
    maintenance_level: str | None = None
    goal_score: float = Field(description="Deprecated, will be removed in the next release: the weighted mean "
                                          "of the goal criteria (use contributions)")
    cost_score: float = Field(description="Deprecated, will be removed in the next release: the cost "
                                          "criterion's value (use contributions)")


class InsufficientMeasure(BaseModel):
    slug: str = Field(description="The measure's slug (its UUID if it has none), for get_measure_detail")
    name: str
    reason: str = Field(description="Which goal scores are missing or under review")


class SiteConstraint(BaseModel):
    code: str = Field(description="The constraint layer: natura2000, groundwater_protection or monument_zone "
                                  "(protected townscapes only)")
    label: str
    at_point: bool | None = Field(default=None, description="For a point: whether the point lies in the area")
    buurt_share: float | None = Field(default=None, description="Share of the buurt inside the area, 0-1")
    compatibility: str | None = Field(
        default=None,
        description="The catalogue's rule for this measure and this constraint (measure_constraints), not yet "
                    "reviewed: read 'incompatible' as 'needs a permit or an assessment', not as impossible. "
                    "None: the catalogue has no rule for it")
    explanation: str | None = None


class SiteLayerStatus(BaseModel):
    code: str
    label: str
    coverage: Literal["national", "partial", "none"] = Field(
        description="national: the layer covers the whole country, so 'not_found' means none there; "
                    "partial: it covers only part of it, so absence says nothing; none: no layer is loaded, "
                    "so it was not checked at all")
    status: Literal["applies", "nearby", "not_found", "not_evaluated"] = Field(
        description="applies: at the point (or in part of the buurt); nearby: in the point's buurt but not at "
                    "the point; not_found: checked, none (national layers only); not_evaluated: not checked, or "
                    "the layer does not cover the whole country and nothing was found")
    at_point: bool | None = None
    buurt_share: float | None = None
    source: str | None = None


class SiteDetail(BaseModel):
    buurt_code: str | None = None
    buurt_name: str | None = None
    gemeente_code: str | None = None
    address_density: float | None = Field(default=None, description="Addresses per km2 around the buurt "
                                                                    "(CBS omgevingsadressendichtheid)")
    address_density_pct: float | None = Field(default=None, description="The buurt's percentile among all "
                                                                        "Dutch buurten, 0-100")
    urbanity: str | None = Field(default=None, description="CBS urbanity class from address_density")
    layers: list[SiteLayerStatus] = Field(default_factory=list, description="Every constraint layer checked")
    used_for: str = Field(default="information only: protected areas and urban form are shown per measure and never "
                                  "change a score or the order")


class PlaceIndicator(BaseModel):
    indicator: str
    label: str
    value: float | None = Field(default=None, description="For a municipality: the mean over its buurten, weighted "
                                                          "by residents")
    unit: str
    percentile: float | None = Field(default=None, description="For a buurt: its place among the inhabited Dutch "
                                                               "buurten, 0-100. For a municipality: the mean of its "
                                                               "buurten's percentiles, weighted by residents, so not "
                                                               "the percentile of value. A high percentile is a high "
                                                               "value, not always a high need")
    percentile_range: list[float] | None = Field(default=None, description="For a municipality: the 10th and 90th "
                                                                           "percentile of its buurten, so how much "
                                                                           "they differ")


class CriterionNeed(BaseModel):
    need: float | None = Field(default=None, description="0-100: the mean of the national percentiles of the "
                                                         "indicators in based_on (for trees: 100 minus it), 50 is "
                                                         "about the median buurt. An index, not a share of buurten: "
                                                         "do not say 'higher than in N% of neighbourhoods'. null: no "
                                                         "data, counted as the median")
    multiplier: float = Field(description="What was done to the criterion's weight before scaling, 0.67 to 1.5 (the "
                                          "same as need_multiplier in weights)")
    based_on: list[str] = Field(description="The indicators used (a high need is a low canopy_pct, a high value of "
                                            "the others)")
    note: str | None = None


class PlaceUsed(BaseModel):
    """The place whose facts shaped the order."""

    level: Literal["buurt", "gemeente"]
    area_code: str
    area_name: str | None = None
    buurt_count: int | None = Field(default=None, description="For a municipality: its inhabited buurten")
    residents: int | None = None
    need: dict[str, CriterionNeed] = Field(description="Local need per criterion; drought and cost have no need data")
    indicators: list[PlaceIndicator] = Field(description="The facts behind the need and the surface deduction")
    sources: list[str] = Field(description="Source and licence of the indicators: cite them when you show the facts")
    dataset_versions: list[str] = Field(default_factory=list)
    effect: str = Field(description="What the place changed in the top of the order, compared with the order without it")


class RankContext(BaseModel):
    place_need: Literal["used", "partly_used", "no_data"] = Field(
        default="no_data",
        description="Whether the place's heat, rain, trees and surface shaped the order (see place); no_data: the "
                    "order is the policy profile's own, the same for every municipality")
    municipality_policy: Literal["not_used"] = Field(
        default="not_used", description="Municipal policy and subsidies are not part of the score")
    site: Literal["point", "buurt", "not_evaluated", "unavailable"] = Field(
        default="not_evaluated",
        description="point / buurt: the site given was checked for constraints and urban form (information "
                    "only); not_evaluated: no site was given; unavailable: a site was given but the site "
                    "check could not run (see caveats)")
    site_detail: SiteDetail | None = Field(default=None, description="What the site check found, when it ran")


class RankResult(BaseModel):
    gemeente_code: str
    gemeente_name: str
    policy_profile: str
    goal: str | None = Field(default=None, description="The goal the ranking favoured, as given (None: no goal)")
    goal_boosted: bool = Field(
        default=False,
        description="True when the goal's weight was raised 1.5x; False when no goal was given "
                    "or the policy profile has no weight for it (then the ranking is the profile's own)",
    )
    methodology_version: str = Field(description="The ranking method; scores of different versions do not compare")
    weights: dict[str, CriterionWeight] = Field(default_factory=dict, description="Weight per criterion")
    goal_weights: dict[str, float] = Field(
        default_factory=dict,
        description="Deprecated, will be removed in the next release: the same weights as `weights`, as numbers",
    )
    place: PlaceUsed | None = Field(default=None, description="The place whose facts shaped the order, and how; "
                                                              "None: no data for it")
    context_used: RankContext = Field(default_factory=RankContext,
                                      description="Which local inputs the ranking used")
    caveats: list[str] = Field(default_factory=list, description="Limits of this ranking: tell the user")
    scoring: str = Field(default="", description="How final_score is computed")
    measures: list[RankedMeasure]
    count: int
    insufficient_data: list[InsufficientMeasure] = Field(
        default_factory=list,
        description="Measures not ranked because less than 60% of their goal weight rests on real scores",
    )
    insufficient_count: int = Field(default=0, description="Number of measures in insufficient_data")
    last_updated: str | None = None


class ContextSummary(BaseModel):
    buurt_code: str | None = None
    buurt_name: str | None = None
    wijk_code: str | None = None
    gemeente_code: str | None = None
    gemeente_name: str | None = None
    population_density: float | None = None
    dist_green_km: float | None = None
    dist_park_km: float | None = None
    dist_water_km: float | None = None
    good_health_pct: float | None = None
    overweight_pct: float | None = None
    leefbaarometer_fysiek: float | None = None
    woz_value: float | None = None
    avg_income: float | None = Field(
        default=None,
        description="Average personal income per inhabitant of the buurt, in thousands of euro (see "
                    "avg_income_unit): 31.4 is EUR 31,400",
    )
    avg_income_unit: str | None = Field(
        default=None, description="The unit of avg_income, as CBS gives it; null when avg_income is null")
    avg_income_source: str | None = Field(
        default=None,
        description="The CBS table avg_income comes from and its year (2023 or 2024: which one is not known "
                    "per buurt here); null when avg_income is null",
    )
    last_updated: str | None = None


class ComparisonEntry(BaseModel):
    name: str
    slug: str | None = None
    category: str
    scale: str | None = None
    maintenance_level: str | None = None
    goal_scores: dict[str, int] = Field(default_factory=dict)
    capex_typical: float | None = Field(default=None, description="Build cost, in unit_basis")
    opex_typical: float | None = Field(default=None, description="Yearly maintenance cost, in unit_basis")
    unit_basis: str | None = Field(default=None, description="Of capex_typical and opex_typical: per_m2, per_unit, "
                                                             "per_linear_m or lump_sum. Compare costs only "
                                                             "between measures with the same unit_basis")
    currency: str | None = None
    price_year: int | None = None
    prices: list[UnitPrice] = Field(default_factory=list, description="Price per unit and setting, for "
                                                                      "measures priced that way")
    cost_note: str | None = None
    retention_mm: float | None = None
    cooling_effect_deg_c: float | None = None
    infiltration_rate_mm_hr: float | None = None
    ranges: dict[str, str] = Field(
        default_factory=dict,
        description="For retention_mm, cooling_effect_deg_c or infiltration_rate_mm_hr that is null because its "
                    "source gives only a range: that range. Null without a range here means no data",
    )
    data_completeness: float | None = Field(default=None, description="How complete the catalog data for this measure is, in percent (0-100)")


class CompareResult(BaseModel):
    measures: list[ComparisonEntry]
    count: int
    not_found: list[str] = Field(
        default_factory=list,
        description="Requested slugs that match no active measure",
    )
    last_updated: str | None = None
