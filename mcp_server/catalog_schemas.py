"""Pydantic response models for BGI catalog MCP tools."""

from __future__ import annotations

from typing import Literal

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


class PerformanceParam(BaseModel):
    parameter_key: str
    display_name: str | None = None
    value_typical: float | None = None
    value_min: float | None = None
    value_max: float | None = None
    unit: str | None = None
    confidence: str | None = None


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


class PolicyRequirement(BaseModel):
    requirement_type: str
    requirement_text: str
    measure_name: str | None = Field(default=None, description="The first of measure_names")
    measure_names: list[str] = Field(
        default_factory=list,
        description="Every measure this rule is linked to (one rule can cover several measures)",
    )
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


class PolicyResult(BaseModel):
    gemeente_code: str
    gemeente_name: str
    requirements: list[PolicyRequirement]
    count: int
    truncated: bool = Field(
        default=False,
        description="More requirements are on record than were returned: raise limit or filter by measure_slug",
    )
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
    weight: float = Field(description="Share of final_score, after the goal boost; all weights sum to 1")
    profile_weight: float = Field(description="The raw weight in the policy profile (policy_weights)")
    boosted: bool = Field(default=False, description="True when the goal argument raised this weight 1.5x")
    source: str = Field(description="Where the weight comes from")


class Contribution(BaseModel):
    criterion: str = Field(description="heat, flood, drought, biodiversity or cost")
    weight: float
    value: float = Field(description="The measure's value for this criterion, 0-100 (higher is better; "
                                     "for cost: cheaper)")
    imputed: bool = Field(description="True: the measure has no usable value, so a fixed reference value "
                                      "of the methodology is used. Say so when you present this measure")
    contribution: float = Field(description="weight x value; the contributions add up to final_score")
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


class RankedMeasure(BaseModel):
    rank: int
    tier: int = Field(description="Measures whose score_range overlaps that of the tier's first measure share "
                                  "a tier: present measures within a tier as equally good, not as #1 vs #2")
    measure_id: str
    name: str
    name_nl: str | None = None
    slug: str | None = None
    category: str
    final_score: float = Field(description="Sum of the contributions, 0-100")
    score_range: list[float] = Field(description="[low, high]: final_score +/- (5 + 30 x (1 - completeness)), "
                                                 "a heuristic band, not a confidence interval")
    completeness: float = Field(description="Share of the weight that rests on the measure's own values (0-1)")
    goal_completeness: float = Field(description="The same share over the goal criteria only; below 0.6 a "
                                                 "measure is listed under insufficient_data instead")
    contributions: list[Contribution]
    weakest_criterion: str = Field(description="The criterion that costs this measure the most points "
                                               "(largest weight x (100 - value))")
    cost: RankCost
    feasibility: Literal["not_evaluated"] = Field(
        default="not_evaluated",
        description="Whether the measure fits a site. not_evaluated: no site was checked (constraints such as "
                    "monuments, Natura 2000 or cables are not part of this ranking)",
    )
    scale: str | None = Field(default=None, description="Information only: the scale the measure works at")
    urban_form_suitability: str | None = Field(default=None, description="Information only, not used in the score")
    maintenance_level: str | None = None
    goal_score: float = Field(description="Deprecated, will be removed in the next release: the weighted mean "
                                          "of the goal criteria (use contributions)")
    cost_score: float = Field(description="Deprecated, will be removed in the next release: the cost "
                                          "criterion's value (use contributions)")


class InsufficientMeasure(BaseModel):
    measure_id: str
    name: str
    slug: str | None = None
    goal_completeness: float = Field(description="Share of the goal weight on real scores (below 0.6)")
    missing: list[str] = Field(description="Goal criteria without a usable score")
    reasons: list[str]


class RankContext(BaseModel):
    municipality_policy: Literal["not_used"] = Field(
        default="not_used", description="Municipal policy and subsidies are not part of the score")
    site: Literal["not_evaluated"] = Field(
        default="not_evaluated", description="No site or neighbourhood was checked")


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
    context_used: RankContext = Field(default_factory=RankContext,
                                      description="Which local inputs the ranking used")
    caveats: list[str] = Field(default_factory=list, description="Limits of this ranking: tell the user")
    scoring: str = Field(default="", description="How final_score is computed")
    measures: list[RankedMeasure]
    count: int
    insufficient_data: list[InsufficientMeasure] = Field(
        default_factory=list,
        description="Measures not ranked because too little of their goal weight rests on real scores",
    )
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
    avg_income: float | None = None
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
    data_completeness: float | None = Field(default=None, description="How complete the catalog data for this measure is, in percent (0-100)")


class CompareResult(BaseModel):
    measures: list[ComparisonEntry]
    count: int
    not_found: list[str] = Field(
        default_factory=list,
        description="Requested slugs that match no active measure",
    )
    last_updated: str | None = None
