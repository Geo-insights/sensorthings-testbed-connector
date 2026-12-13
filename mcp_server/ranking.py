"""rank-v3: the arithmetic behind rank_measures, with no I/O.

Why a module of its own: the ranking must be explainable term by term and testable
without a database. Everything here is a pure function of one measure, the weights, the
place and the frozen constants below, so a measure's score never depends on which other
measures are in the catalogue (adding or removing one cannot reorder the rest).

Place. Since rank-v3 the weights are those of the place and a measure can lose points where
the surface it needs is scarce; mcp_server/place_need.py works both out. This module only
applies them. Without place data the scores and the order are exactly rank-v2.1's.

Lineage. The MVP's V3 engine (Geo-Insights-MVP backend/services/ranking_engine.py)
ranks with VIKOR. With its reference points pinned at 1 (best) and 0 (worst), V3's group
utility is S = sum_j w_j * (1 - f_j) (ranking_engine.py:333-400), so 100 * (1 - S) is
the plain weighted sum used here; its R (the largest weighted regret) is our
weakest_criterion. V3's Q is left out on purpose: it is renormalised over the active set,
so adding a measure can reorder the others, and it cannot be split into contributions.
V3's uncertainty band, 0.30 * (1 - completeness) (ranking_engine.py:403-418), is kept
with a floor, because a band of 0 for a fully scored measure claims a precision the
catalogue does not have, and widened for weight on a criterion under review (none since
the measure_miner#37 recompute of 2026-12-11; the mechanism stays).

Goal scores. heat, flood, drought and biodiversity are measure_miner's goal scores, computed
with its pick rule (Geo-insights/measure_miner#37, 2026-12-11): per parameter the row with
the highest confidence, then a Dutch region, then the latest, then the median. Heat is
outdoor thermal comfort for people on the street: shade counts only where it is recorded,
and surface or indoor cooling is not counted as air cooling.

Frozen values. Imputation uses REFERENCE_VALUES, fixed per methodology version and
derived once from the catalogue as it was on REFERENCE_SNAPSHOT (the derivation is
checked by tests/test_mcp_ranking.py against tests/mcp_eval/catalog_snapshot.json).
They are never recomputed from the live set: a median over the live set would make one
measure's score depend on the others.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from statistics import median
from typing import Any

# rank-v2.1 (2026-12-11): rank-v2's formula with the reference values re-derived from the
# catalogue after measure_miner#37. A new reference snapshot is a new version: the same
# measure can get a different imputed value, so answers of different versions do not compare.
# rank-v3 (2026-12-12): the order differs per place (owner decision; mcp_server/place_need.py).
METHODOLOGY_VERSION = "rank-v3"

GOAL_CRITERIA: tuple[str, ...] = ("heat", "flood", "drought", "biodiversity")
COST_CRITERION = "cost"
CRITERIA: tuple[str, ...] = (*GOAL_CRITERIA, COST_CRITERION)

# A goal argument multiplies that goal's profile weight (the documented behaviour since
# the first release; kept so the same question gives a comparable answer).
GOAL_BOOST = 1.5

# A measure is ranked only when at least this share of its goal weight rests on real
# scores. Cost is left out of this test on purpose: a measure priced per tree has no
# per-m2 cost, and that alone must never remove it (owner decision 2026-12-10).
MIN_GOAL_COMPLETENESS = 0.6

# Cost criterion. c = capex + OPEX_YEARS * yearly opex, both in EUR per m2: a simple,
# undiscounted ten-year horizon so that a cheap-to-build but costly-to-keep measure does
# not look cheap. The score is log-scaled because prices in the catalogue span more than
# an order of magnitude (80 to 1,200 EUR per m2 over ten years on 2026-12-10).
OPEX_YEARS = 10
# Round values just outside that spread, so no comparable measure in the catalogue
# scores 0 or 100 at the edge; a price above COST_ANCHOR_HIGH clamps to 0 and says so.
COST_ANCHOR_LOW = 50.0
COST_ANCHOR_HIGH = 2000.0

# score_range = final +/- (BAND_FLOOR + BAND_PER_MISSING * (1 - completeness)). A
# heuristic, not a confidence interval: the floor stands for the known spread of the
# catalogue's inputs (duplicate performance rows up to 10x apart), the second term for
# weight that rests on reference values instead of the measure's own data.
BAND_FLOOR = 5.0
BAND_PER_MISSING = 30.0
# A third term widens the band by BAND_PER_UNDER_REVIEW x the weight that rests on a
# criterion under review (UNDER_REVIEW_CRITERIA). Also a heuristic: a score whose
# definition is about to change is counted as half as uncertain as no score at all, so
# a ranking that leans on such a criterion cannot single out one measure as clearly best.
BAND_PER_UNDER_REVIEW = 15.0

# Reference values (0-100) used when a criterion has no usable value: the median of the
# real values in the catalogue snapshot of REFERENCE_SNAPSHOT (goal scores without the
# UNVERIFIABLE_SCORES; cost over the measures with a per-m2 capex and opex).
REFERENCE_SNAPSHOT = "2026-12-11"
REFERENCE_VALUES: dict[str, float] = {
    "heat": 23.0,
    "flood": 41.0,
    "drought": 27.0,
    "biodiversity": 58.0,
    "cost": 53.3,
}

# Stored scores that cannot be recomputed from the catalogue's own parameters, keyed by
# (slug, goal): treated as missing (imputed) even when a score is on record. Empty since
# the measure_miner#37 recompute of 2026-12-11 removed every unscorable score from the
# catalogue (the six listed by the catalog audit of 2026-12-10 no longer exist); the
# mechanism stays for the next audit.
UNVERIFIABLE_LIST_VERSION = "measure-miner-37-recompute-2026-12-11: unscorable scores removed from the catalogue"
UNVERIFIABLE_SCORES: dict[tuple[str, str], str] = {}

# Criteria whose every score is under review, with the note shown on each of them. The
# values are used as they are (owner decision 2026-12-10: the MCP flags scores it cannot
# trust, it does not fix them), so they count towards completeness, but every
# contribution says so and the score_range widens (BAND_PER_UNDER_REVIEW). Empty since
# 2026-12-11: heat, the one criterion listed, was redefined as outdoor thermal comfort and
# recomputed (Geo-insights/measure_miner#37). The mechanism stays for the next criterion.
UNDER_REVIEW_LIST_VERSION = "measure-miner-37-recompute-2026-12-11: heat no longer under review"
UNDER_REVIEW_CRITERIA: dict[str, str] = {}

# A per-unit or per-metre measure_costs row is checked against the catalogue's own
# estimate (bgi_measures.capex_cost_estimate_per_m2). Despite the column's name, for
# every measure priced per unit or per metre on 2026-12-10 it holds that unit's price and
# equals the measure_costs row, except where the owner has since set a new price
# (tree-trench: 5,945 against a 2025 row of 1,500, until the row was repriced by
# 2026-12-11). A disagreement means the row may be stale, so neither number is shown as
# the price.
_ESTIMATE_CHECKED_BASES = ("per_unit", "per_linear_m")
_ESTIMATE_REL_TOLERANCE = 0.01

# Which priced row to show when no per-m2 price exists: a unit price says more than a
# project total, so lump sums come last.
_DISPLAY_BASIS_ORDER = ("per_m2", "per_unit", "per_linear_m")


# -- Inputs -------------------------------------------------------------------------


@dataclass(frozen=True)
class CostRow:
    """One measure_costs row."""

    cost_type: str
    unit_basis: str
    value_typical: float
    currency: str | None = None
    price_year: int | None = None
    region: str | None = None


@dataclass(frozen=True)
class UnitPrice:
    """A labelled price per unit from geometry_template.unit_prices (e.g. a tree in paving)."""

    label: str
    capex: float | None
    opex: float | None


@dataclass(frozen=True)
class MeasureInput:
    measure_id: str
    slug: str | None
    scores: Mapping[str, float]
    costs: Sequence[CostRow] = ()
    unit_prices: Sequence[UnitPrice] = ()
    # bgi_measures.capex_cost_estimate_per_m2 and the date of the measure's record: only
    # used to spot a per-unit measure_costs row that the catalogue has since repriced.
    catalogue_capex: float | None = None
    catalogue_updated: str | None = None

    @property
    def key(self) -> str:
        """The stable tie-break: slug, or the id for a measure without one."""
        return self.slug or self.measure_id


@dataclass(frozen=True)
class Weight:
    criterion: str
    weight: float  # normalised, all weights sum to 1
    profile_weight: float  # as stored in policy_weights
    boosted: bool
    # Set by place_need.localise: the weight before the place's need, and the need's multiplier.
    plain: float | None = None
    multiplier: float = 1.0
    goal_held: bool = False  # the multiplier was raised so that the caller's goal keeps its weight

    @property
    def without_place(self) -> float:
        return self.weight if self.plain is None else self.plain


# -- Weights ------------------------------------------------------------------------


def resolve_weights(profile_weights: Mapping[str, float], goal: str | None) -> tuple[dict[str, Weight], bool, list[str]]:
    """(weights per criterion, whether the goal was boosted, profile goals left out).

    The profile's 'cost' row is the weight of the cost criterion: no measure has a 'cost'
    goal score, so reading it as one (as before) only diluted the other goals. Goals the
    ranking has no criterion for (social, economic) are reported, not used.
    """
    raw: dict[str, float] = {}
    ignored: list[str] = []
    for name, value in sorted(profile_weights.items()):
        w = float(value)
        if name in CRITERIA:
            if w > 0:
                raw[name] = w
        elif w > 0:
            ignored.append(name)
    if not raw:
        raise ValueError("the profile gives no positive weight to any criterion")
    boosted = goal is not None and goal in raw and goal in GOAL_CRITERIA
    scaled = {c: w * (GOAL_BOOST if boosted and c == goal else 1.0) for c, w in raw.items()}
    total = sum(scaled.values())
    weights = {c: Weight(c, scaled[c] / total, raw[c], boosted and c == goal) for c in CRITERIA if c in scaled}
    return weights, boosted, ignored


# -- Cost ---------------------------------------------------------------------------


def pick_row(rows: Iterable[CostRow], cost_type: str, unit_basis: str) -> CostRow | None:
    """The one price for (cost_type, unit_basis), chosen the same way every time.

    Rows from the Netherlands win over other regions, then the latest price year (rows
    with a year over rows without), then the median of what is left. A median across
    regions or years would mix US 2018 prices with NL 2025 ones without indexing
    (depaved-garden: NL 60 against three US rows of 161 to 430).
    """
    group = [r for r in rows
             if r.cost_type == cost_type and r.unit_basis == unit_basis
             and r.value_typical is not None and r.value_typical > 0]
    if not group:
        return None
    dutch = [r for r in group if (r.region or "").upper() == "NL"]
    group = dutch or group
    years = [r.price_year for r in group if r.price_year is not None]
    if years:
        group = [r for r in group if r.price_year == max(years)]
    group.sort(key=lambda r: (r.value_typical, r.currency or "", r.region or ""))
    first = group[0]
    return CostRow(cost_type, unit_basis, float(median(r.value_typical for r in group)),
                   first.currency, first.price_year, first.region)


def cost_score(c: float) -> tuple[float, bool]:
    """(score 0-100, clamped) for a ten-year cost c in EUR per m2: cheaper is higher."""
    if c <= 0:
        return 100.0, True
    span = math.log(COST_ANCHOR_HIGH) - math.log(COST_ANCHOR_LOW)
    f = 100.0 * (math.log(COST_ANCHOR_HIGH) - math.log(c)) / span
    if f < 0:
        return 0.0, True
    if f > 100:
        return 100.0, True
    return f, False


@dataclass(frozen=True)
class CostAssessment:
    """What the cost criterion used, and the price to show."""

    value: float  # the criterion value, 0-100
    imputed: bool
    comparable: bool  # a per-m2 capex and opex were found, so the value is the measure's own
    capex: float | None
    opex: float | None
    unit_basis: str | None
    currency: str | None
    price_year: int | None
    region: str | None
    ten_year_cost_per_m2: float | None
    price_source: str | None  # "measure_costs" | "unit_prices" | "under_review" | None
    prices: tuple[UnitPrice, ...] = ()
    note: str | None = None


def display_row(rows: Sequence[CostRow], cost_type: str) -> CostRow | None:
    """The row to show when no comparable per-m2 price exists: per m2, per unit, per
    linear metre, any other basis, and a lump sum last."""
    bases = sorted({r.unit_basis for r in rows if r.cost_type == cost_type})
    ordered = [b for b in _DISPLAY_BASIS_ORDER if b in bases] + \
              [b for b in bases if b not in _DISPLAY_BASIS_ORDER and b != "lump_sum"] + \
              (["lump_sum"] if "lump_sum" in bases else [])
    for basis in ordered:
        row = pick_row(rows, cost_type, basis)
        if row is not None:
            return row
    return None


def assess_cost(costs: Sequence[CostRow], unit_prices: Sequence[UnitPrice] = (),
                catalogue_capex: float | None = None, catalogue_updated: str | None = None) -> CostAssessment:
    """The cost criterion of one measure, and the price to show with it."""
    capex = pick_row(costs, "capex", "per_m2")
    opex = pick_row(costs, "opex_annual", "per_m2")
    reference = REFERENCE_VALUES[COST_CRITERION]

    if capex is not None and opex is not None:
        c = capex.value_typical + OPEX_YEARS * opex.value_typical
        f, clamped = cost_score(c)
        note = None
        if clamped:
            note = (f"ten-year cost {c:.0f} EUR/m2 lies outside the scale "
                    f"({COST_ANCHOR_LOW:.0f}-{COST_ANCHOR_HIGH:.0f}); the score is clamped")
        return CostAssessment(f, False, True, capex.value_typical, opex.value_typical, "per_m2",
                              capex.currency, capex.price_year, capex.region, c, "measure_costs", (), note)

    if unit_prices:
        # The owner's unit prices (Plan uses them) win over older measure_costs rows.
        return CostAssessment(
            reference, True, False, None, None, "per_unit", "EUR", None, None, None, "unit_prices",
            tuple(sorted(unit_prices, key=lambda p: p.label)),
            "priced per unit, with a price per setting; there is no per-m2 price, so the cost "
            "criterion uses the fixed reference value",
        )

    if capex is not None:
        # A per-m2 build cost without a per-m2 maintenance cost: counting maintenance as
        # free would make the measure look cheap, so the reference value is used instead.
        return CostAssessment(
            reference, True, False, capex.value_typical, None, "per_m2", capex.currency,
            capex.price_year, capex.region, None, "measure_costs", (),
            "no per-m2 maintenance cost on record; the cost criterion uses the fixed reference value",
        )

    shown = display_row(costs, "capex")
    if shown is None:
        return CostAssessment(reference, True, False, None, None, None, None, None, None, None, None, (),
                              "no cost on record; the cost criterion uses the fixed reference value")
    if (shown.unit_basis in _ESTIMATE_CHECKED_BASES and catalogue_capex is not None and catalogue_capex > 0
            and not math.isclose(catalogue_capex, shown.value_typical, rel_tol=_ESTIMATE_REL_TOLERANCE)):
        # Showing the older row would put a price on the table that the catalogue itself
        # no longer holds; showing the estimate would assume its unit. Say both instead.
        year = f"price year {shown.price_year}" if shown.price_year else "no price year"
        updated = f", record updated {catalogue_updated[:10]}" if catalogue_updated else ""
        return CostAssessment(
            reference, True, False, None, None, shown.unit_basis, shown.currency, None, None, None,
            "under_review", (),
            f"price under review, do not use it for budgeting: the measure_costs price "
            f"({shown.value_typical:,.0f} {shown.currency or 'EUR'} {shown.unit_basis}, {year}) disagrees with the "
            f"catalogue's newer estimate ({catalogue_capex:,.0f}{updated}); the cost criterion uses the fixed "
            "reference value",
        )
    shown_opex = pick_row(costs, "opex_annual", shown.unit_basis)
    return CostAssessment(
        reference, True, False, shown.value_typical, shown_opex.value_typical if shown_opex else None,
        shown.unit_basis, shown.currency, shown.price_year, shown.region, None, "measure_costs", (),
        f"priced {shown.unit_basis}, which cannot be compared per m2; the cost criterion uses the "
        "fixed reference value",
    )


# -- Scoring ------------------------------------------------------------------------


@dataclass(frozen=True)
class CriterionValue:
    criterion: str
    weight: float
    value: float
    imputed: bool
    note: str | None = None
    under_review: bool = False  # the measure's own value, from a criterion in UNDER_REVIEW_CRITERIA

    @property
    def contribution(self) -> float:
        return self.weight * self.value


@dataclass
class Scored:
    measure: MeasureInput
    values: list[CriterionValue]
    final: float
    completeness: float
    goal_completeness: float
    low: float
    high: float
    weakest: str
    cost: CostAssessment
    goal_score: float
    deduction: float = 0.0  # 0 or negative: the place's surface term as applied (final never drops below 0)
    rank: int = 0
    tier: int = 0


@dataclass
class Insufficient:
    measure: MeasureInput
    goal_completeness: float
    missing: list[str]
    reasons: list[str]

    @property
    def short_reason(self) -> str:
        """One line for the answer: which goal scores are missing and which are under review.

        The full notes (``reasons``) are four long sentences per measure; a client asking
        for three measures got fourteen of these, so the answer carries only this line."""
        no_score = [c for c in self.missing if (self.measure.slug or "", c) not in UNVERIFIABLE_SCORES]
        review = [c for c in self.missing if (self.measure.slug or "", c) in UNVERIFIABLE_SCORES]
        parts = []
        if no_score:
            parts.append("no score for " + ", ".join(no_score))
        if review:
            parts.append("score under review for " + ", ".join(review))
        return f"{'; '.join(parts)} ({self.goal_completeness:.0%} of the goal weight has real scores)"


@dataclass
class RankOutcome:
    ranked: list[Scored] = field(default_factory=list)
    insufficient: list[Insufficient] = field(default_factory=list)


def _goal_value(measure: MeasureInput, goal: str) -> tuple[float, bool, str | None]:
    """(value, imputed, why imputed) for one goal criterion."""
    reference = REFERENCE_VALUES[goal]
    review = UNVERIFIABLE_SCORES.get((measure.slug or "", goal))
    if review is not None:
        return reference, True, f"score under review ({review}); fixed reference value used"
    raw = measure.scores.get(goal)
    if raw is None:
        return reference, True, "no score on record; fixed reference value used"
    return float(raw), False, UNDER_REVIEW_CRITERIA.get(goal)


def score_measure(measure: MeasureInput, weights: Mapping[str, Weight],
                  deductions: Mapping[str, float] | None = None) -> Scored | Insufficient:
    """One measure's score, or the reason it cannot be ranked. Depends on nothing else.

    deductions: points (0 or negative) per slug, from the place's surface (place_need.surface_terms).
    """
    values: list[CriterionValue] = []
    cost = assess_cost(measure.costs, measure.unit_prices, measure.catalogue_capex, measure.catalogue_updated)
    for criterion in CRITERIA:
        w = weights.get(criterion)
        if w is None:
            continue
        if criterion == COST_CRITERION:
            values.append(CriterionValue(criterion, w.weight, cost.value, cost.imputed,
                                         cost.note if cost.imputed else None))
        else:
            value, imputed, note = _goal_value(measure, criterion)
            values.append(CriterionValue(criterion, w.weight, value, imputed, note,
                                         under_review=not imputed and criterion in UNDER_REVIEW_CRITERIA))

    goal_values = [v for v in values if v.criterion in GOAL_CRITERIA]
    goal_weight = sum(v.weight for v in goal_values)
    # With the weights before the place's need, so a place never changes which measures are ranked.
    plain_weight = sum(weights[v.criterion].without_place for v in goal_values)
    goal_completeness = (sum(weights[v.criterion].without_place for v in goal_values if not v.imputed)
                         / plain_weight) if plain_weight else 1.0
    if goal_completeness < MIN_GOAL_COMPLETENESS:
        missing = [v.criterion for v in goal_values if v.imputed]
        return Insufficient(measure, goal_completeness, missing,
                            [f"{v.criterion}: {v.note}" for v in goal_values if v.imputed])

    total = sum(v.contribution for v in values)
    deduction = max(-total, min(0.0, (deductions or {}).get(measure.slug or "", 0.0)))
    final = total + deduction
    completeness = sum(v.weight for v in values if not v.imputed)
    under_review = sum(v.weight for v in values if v.under_review)
    band = BAND_FLOOR + BAND_PER_MISSING * (1.0 - completeness) + BAND_PER_UNDER_REVIEW * under_review
    # V3's R: the criterion with the largest weighted regret; ties go to CRITERIA order.
    weakest = max(values, key=lambda v: v.weight * (100.0 - v.value)).criterion
    goal_score = (sum(v.contribution for v in goal_values) / goal_weight) if goal_weight else 0.0
    return Scored(measure, values, final, completeness, goal_completeness,
                  max(0.0, final - band), min(100.0, final + band), weakest, cost, goal_score, deduction)


def rank(measures: Iterable[MeasureInput], weights: Mapping[str, Weight],
         deductions: Mapping[str, float] | None = None) -> RankOutcome:
    """Score every measure, order them and group them into tiers.

    Order: final score, then completeness (more real data first), then slug, so equal
    scores always come out the same way. A tier holds the measures whose score_range
    overlaps that of the tier's first (best) measure: their order within it is not
    meaningful given the uncertainty.
    """
    outcome = RankOutcome()
    for measure in measures:
        result = score_measure(measure, weights, deductions)
        if isinstance(result, Scored):
            outcome.ranked.append(result)
        else:
            outcome.insufficient.append(result)
    outcome.ranked.sort(key=lambda s: (-s.final, -s.completeness, s.measure.key))
    outcome.insufficient.sort(key=lambda i: i.measure.key)

    tier, anchor_low = 0, math.inf
    for position, scored in enumerate(outcome.ranked, start=1):
        scored.rank = position
        if scored.high < anchor_low:
            tier += 1
            anchor_low = scored.low
        scored.tier = tier
    return outcome


# -- Site context: information only ---------------------------------------------------
#
# Owner decision 2026-12-10: a constraint at the site (Natura 2000, a groundwater protection
# area, a protected townscape) is shown as "permit or assessment needed" and never blocks a
# measure or lowers its score, until each catalogue rule has been reviewed. The catalogue's
# rules say "incompatible" for street trees in any monument zone, which would drop trees from
# most city centres. Urban-form fit is shown the same way: as information, not as a screen.
# Nothing in this section feeds score_measure, so a protected area can never change the order
# (the place's heat, rain, trees and surface do, since rank-v3: mcp_server/place_need.py).

SITE_LIST_VERSION = "owner-decision-2026-12-10"


@dataclass(frozen=True)
class SiteLayer:
    code: str  # measure_constraints.constraint_type_code of the catalogue
    label: str
    # "national", "partial" or "none" (no layer loaded, so not checked): the default when
    # the database does not say.
    coverage: str


# The layers the site check knows about (national open data only; never a layer derived
# from a customer's project area). bgi_catalog.mcp_site_context reports coverage only on
# rows of layers that apply; bgi_catalog.mcp_site_context_layers() lists every layer it
# checks, and when that list is read it overrides the defaults below. As platform migration
# 071 is written (2026-12-10), natura2000 and groundwater_protection are whitelisted and
# reach all 12 provinces. No heritage layer is whitelisted: prod has no national layer of
# RCE protected townscapes (the 7 RCE polygons on prod were loaded for one customer's area,
# and only 3 of them are townscapes), so townscapes are not checked anywhere ("none").
SITE_LAYERS: tuple[SiteLayer, ...] = (
    SiteLayer("natura2000", "Natura 2000 area", "national"),
    SiteLayer("groundwater_protection", "groundwater protection area", "national"),
    SiteLayer("monument_zone", "protected townscape (RCE beschermd stads- of dorpsgezicht)", "none"),
)
# Names the site function may use for the heritage layer, mapped to the catalogue's code.
SITE_CODE_ALIASES: dict[str, str] = {"protected_townscape": "monument_zone", "heritage": "monument_zone"}
_SITE_CODE_RE = re.compile(r"^[a-z0-9_]{1,40}$")


@dataclass(frozen=True)
class SiteFinding:
    """What one layer says about the site."""

    code: str  # the catalogue's constraint code
    label: str
    coverage: str
    status: str  # applies | nearby | not_found | not_evaluated
    at_point: bool | None = None
    buurt_share: float | None = None
    source: str | None = None


@dataclass(frozen=True)
class Site:
    mode: str  # "point" or "buurt"
    buurt_code: str | None
    buurt_name: str | None
    gemeente_code: str | None
    gemeente_name: str | None
    address_density: float | None
    address_density_pct: float | None
    layers: tuple[SiteFinding, ...]

    @property
    def applying(self) -> list[SiteFinding]:
        return [f for f in self.layers if f.status == "applies"]

    @property
    def all_clear(self) -> bool:
        """No layer applies and every layer reaches the whole country, so 'none found' means something."""
        return all(f.status == "not_found" for f in self.layers)


def site_code(raw: Any) -> str | None:
    """The catalogue code for a constraint code from the site function, or None if it is not a code."""
    if not isinstance(raw, str) or not _SITE_CODE_RE.match(raw):
        return None
    return SITE_CODE_ALIASES.get(raw, raw)


def _status(applies: bool, nearby: bool, coverage: str, checked: bool = True) -> str:
    if applies:
        return "applies"
    if nearby:
        return "nearby"
    return "not_found" if coverage == "national" and checked else "not_evaluated"


def checked_layers(rows: Iterable[Mapping[str, Any]]) -> dict[str, tuple[str, bool]]:
    """code -> (coverage, shares computed) from the rows of bgi_catalog.mcp_site_context_layers()."""
    out: dict[str, tuple[str, bool]] = {}
    for r in rows:
        code = site_code(r.get("constraint_code"))
        if code is None:
            continue
        coverage = str(r["layer_coverage"]) if r.get("layer_coverage") in ("national", "partial") else "partial"
        before = out.get(code)
        if before is not None and "partial" in (before[0], coverage):
            coverage = "partial"
        computed = r.get("share_computed_at") is not None and (before is None or before[1])
        out[code] = (coverage, computed)
    return out


def parse_site(rows: Iterable[Mapping[str, Any]], mode: str,
               layers: Mapping[str, tuple[str, bool]] | None = None) -> Site:
    """The rows of bgi_catalog.mcp_site_context as one Site.

    A layer applies at a point when the point lies in it (at_point), and for a buurt when
    any share of the buurt lies in it. For a point, a layer that covers part of the point's
    buurt but not the point is "nearby": shown, but it does not apply to the measure.

    layers: what checked_layers() read from the database, when it could. A known layer that
    is not in it was not checked (coverage "none"). Without it, SITE_LAYERS' defaults hold.
    """
    rows = list(rows)
    head = next((r for r in rows if r.get("buurt_code")), rows[0] if rows else {})
    defaults = {layer.code: layer for layer in SITE_LAYERS}
    if layers is not None:
        # The database's list is the truth about what was checked; the defaults only name the layers.
        defaults = {code: SiteLayer(code, layer.label, layers.get(code, ("none", False))[0])
                    for code, layer in defaults.items()}
        for listed, (coverage, _) in layers.items():
            defaults.setdefault(listed, SiteLayer(listed, listed, coverage))
    merged: dict[str, dict[str, Any]] = {}
    for r in rows:
        code = site_code(r.get("constraint_code"))
        if code is None:
            continue
        entry = merged.setdefault(code, {"at_point": None, "share": None, "label": None, "coverage": None,
                                         "sources": set()})
        if r.get("at_point") is not None:
            entry["at_point"] = bool(r["at_point"]) or bool(entry["at_point"])
        share = number(r.get("buurt_share"))
        if share is not None:
            entry["share"] = max(share, entry["share"] or 0.0)
        entry["label"] = entry["label"] or r.get("constraint_label")
        if r.get("layer_coverage") in ("national", "partial"):
            # Two sources for one layer: the narrower coverage wins, so "clear" is never overclaimed.
            entry["coverage"] = "partial" if "partial" in (entry["coverage"], r["layer_coverage"]) else "national"
        if r.get("source"):
            entry["sources"].add(str(r["source"]))

    findings: list[SiteFinding] = []
    for code in list(defaults) + sorted(c for c in merged if c not in defaults):
        layer = defaults.get(code)
        found = merged.get(code)
        # An unknown layer is taken as partial: nothing is claimed about where it does not reach.
        coverage = (found or {}).get("coverage") or (layer.coverage if layer else "partial")
        label = (found or {}).get("label") or (layer.label if layer else code)
        # A buurt is checked through its precomputed shares; while they are not computed for a
        # layer, its share is unknown and finding nothing there means nothing.
        checked = mode == "point" or layers is None or layers.get(code, ("none", False))[1]
        if found is None:
            findings.append(SiteFinding(code, label, coverage, _status(False, False, coverage, checked)))
            continue
        share = found["share"]
        if mode == "point":
            applies, nearby = bool(found["at_point"]), bool(share and share > 0)
        else:
            applies, nearby = bool((share and share > 0) or found["at_point"]), False
        findings.append(SiteFinding(code, label, coverage, _status(applies, nearby, coverage, checked),
                                    found["at_point"], round(share, 3) if share is not None else None,
                                    ", ".join(sorted(found["sources"])) or None))
    return Site(mode, head.get("buurt_code"), head.get("buurt_name"), head.get("gemeente_code"),
                head.get("gemeente_name"), number(head.get("address_density")),
                number(head.get("address_density_pct")), tuple(findings))


@dataclass(frozen=True)
class MeasureConstraint:
    """An applying site layer with the catalogue's rule for one measure (None: no rule)."""

    finding: SiteFinding
    compatibility: str | None
    explanation: str | None


def feasibility(site: Site, rules: Mapping[str, tuple[str | None, str | None]]
                ) -> tuple[str, list[MeasureConstraint]]:
    """(feasibility, applying constraints) of one measure at the site. Never a score.

    rules: the measure's measure_constraints rows, constraint code -> (compatibility,
    explanation). Every applying layer is listed, with the catalogue's rule when it has one:
    a protected area means a permit or an assessment is needed whatever the rule says.
    """
    applying = [MeasureConstraint(f, *rules.get(f.code, (None, None))) for f in site.applying]
    if applying:
        return "permit_or_assessment_needed", applying
    return ("no_known_constraint" if site.all_clear else "not_evaluated"), []


# Urban-form fit. CBS classifies a buurt's urbanity by its address density
# (omgevingsadressendichtheid, addresses per km2; geo_context.buurt_indicators.address_density):
# 1 >= 2500, 2 1500-2500, 3 1000-1500, 4 500-1000, 5 < 500.
URBANITY_CLASSES: tuple[tuple[float, int, str], ...] = (
    (2500, 1, "very strongly urban"), (1500, 2, "strongly urban"), (1000, 3, "moderately urban"),
    (500, 4, "hardly urban"), (0, 5, "not urban"),
)
# Which CBS classes each density tag of bgi_measures.urban_form_suitability stands for. A
# heuristic of this methodology (to be reviewed with the catalogue), used for information
# only. Other tags (industrial, park, new_development, ...) describe land use, not density,
# and a single site type (flat_roof, street_verge) says nothing about the buurt: no verdict.
URBAN_FORM_CLASSES: dict[str, frozenset[int]] = {
    "inner_city": frozenset({1, 2}),
    "urban": frozenset({1, 2, 3}),
    "suburban": frozenset({2, 3, 4}),
    "rural": frozenset({4, 5}),
}


def urbanity(address_density: float | None) -> tuple[int, str] | None:
    if address_density is None or address_density < 0:
        return None
    for floor, cls, label in URBANITY_CLASSES:
        if address_density >= floor:
            return cls, label
    return None


def urban_form_tags(value: Any) -> list[str]:
    """urban_form_suitability as a list: a Postgres array literal ("{urban,suburban}"), a list or one word."""
    if value is None:
        return []
    if isinstance(value, list | tuple):
        items = [str(v) for v in value]
    else:
        items = str(value).strip().strip("{}").split(",")
    return [t.strip().strip('"') for t in items if t.strip().strip('"')]


def urban_form_fit(suitability: Any, scale: str | None, address_density: float | None) -> tuple[str, str]:
    """("fits" | "unlikely_fit" | "unknown", reason). Information only, never a screen."""
    cls = urbanity(address_density)
    if cls is None:
        return "unknown", "no address density on record for this buurt"
    density = f"the buurt is {cls[1]} (CBS class {cls[0]}, {address_density:,.0f} addresses per km2)"
    tags = urban_form_tags(suitability)
    graded = [t for t in tags if t in URBAN_FORM_CLASSES]
    if not graded:
        if tags:
            return "unknown", f"the catalogue gives {', '.join(tags)}, which says nothing about density; {density}"
        scale_note = f" (scale: {scale})" if scale else ""
        return "unknown", f"the catalogue gives no urban form for this measure{scale_note}; {density}"
    suited = f"the catalogue gives {', '.join(tags)}; {density}"
    if any(cls[0] in URBAN_FORM_CLASSES[t] for t in graded):
        return "fits", suited
    return "unlikely_fit", suited


# -- Reading PostgREST rows ------------------------------------------------------------


def number(value: Any) -> float | None:
    """A float from a PostgREST value (numeric columns may arrive as strings), or None."""
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def cost_rows(rows: Iterable[Mapping[str, Any]]) -> list[CostRow]:
    out: list[CostRow] = []
    for r in rows:
        value = number(r.get("value_typical"))
        if value is None or not r.get("cost_type"):
            continue
        year = r.get("price_year")
        out.append(CostRow(str(r["cost_type"]), str(r.get("unit_basis") or "per_m2"), value,
                           r.get("currency"), int(year) if isinstance(year, int | float) else None, r.get("region")))
    return out


def unit_prices(template: Any) -> list[UnitPrice]:
    """geometry_template.unit_prices as labelled prices ({} or a bad shape gives none)."""
    if not isinstance(template, Mapping):
        return []
    prices = template.get("unit_prices")
    if not isinstance(prices, Mapping):
        return []
    out = []
    for label, entry in prices.items():
        if isinstance(entry, Mapping):
            out.append(UnitPrice(str(label), number(entry.get("capex")), number(entry.get("opex"))))
    return sorted(out, key=lambda p: p.label)


def measure_scores(rows: Iterable[Mapping[str, Any]]) -> dict[str, float]:
    """Goal -> score. Should a goal ever appear twice, the lower score counts (cautious)."""
    out: dict[str, float] = {}
    for r in rows:
        goal, score = r.get("goal"), number(r.get("score"))
        if goal is None or score is None:
            continue
        out[goal] = min(score, out.get(goal, score))
    return out
