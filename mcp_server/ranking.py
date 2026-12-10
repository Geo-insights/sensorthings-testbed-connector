"""rank-v2: the arithmetic behind rank_measures, with no I/O.

Why a module of its own: the ranking must be explainable term by term and testable
without a database. Everything here is a pure function of one measure, the weights and
the frozen constants below, so a measure's score never depends on which other measures
are in the catalogue (adding or removing one cannot reorder the rest).

Lineage. The MVP's V3 engine (Geo-Insights-MVP backend/services/ranking_engine.py)
ranks with VIKOR. With its reference points pinned at 1 (best) and 0 (worst), V3's group
utility is S = sum_j w_j * (1 - f_j) (ranking_engine.py:333-400), so 100 * (1 - S) is
the plain weighted sum used here; its R (the largest weighted regret) is our
weakest_criterion. V3's Q is left out on purpose: it is renormalised over the active set,
so adding a measure can reorder the others, and it cannot be split into contributions.
V3's uncertainty band, 0.30 * (1 - completeness) (ranking_engine.py:403-418), is kept
with a floor, because a band of 0 for a fully scored measure claims a precision the
catalogue does not have, and widened for weight on a criterion under review (heat).

Frozen values. Imputation uses REFERENCE_VALUES, fixed per methodology version and
derived once from the catalogue as it was on REFERENCE_SNAPSHOT (the derivation is
checked by tests/test_mcp_ranking.py against tests/mcp_eval/catalog_snapshot.json).
They are never recomputed from the live set: a median over the live set would make one
measure's score depend on the others.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from statistics import median
from typing import Any

METHODOLOGY_VERSION = "rank-v2"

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
REFERENCE_SNAPSHOT = "2026-12-10"
REFERENCE_VALUES: dict[str, float] = {
    "heat": 29.5,
    "flood": 42.0,
    "drought": 33.0,
    "biodiversity": 53.0,
    "cost": 53.3,
}

# Scores that cannot be recomputed from at least two real parameters (catalog audit of
# 2026-12-10, a re-run of measure_miner's goal_scores formula over measure_performance).
# They are treated as missing until the miner recomputes them (Geo-insights/measure_miner#37).
UNVERIFIABLE_LIST_VERSION = "catalog-audit-2026-12-10"
UNVERIFIABLE_SCORES: dict[tuple[str, str], str] = {
    ("rooftop-agriculture", "heat"): "no heat parameter on record",
    ("rooftop-agriculture", "flood"): "fewer than 2 flood parameters on record",
    ("rooftop-agriculture", "biodiversity"): "fewer than 2 biodiversity parameters on record",
    ("fen-meadow-rewetting", "flood"): "no flood parameter on record",
    ("dynamic-dune-landscape", "biodiversity"): "fewer than 2 biodiversity parameters on record",
    ("wadi-infiltration-swale", "drought"): "fewer than 2 drought parameters on record",
}

# Criteria whose every score is under review, with the note shown on each of them. The
# values are used as they are (owner decision 2026-12-10: the MCP flags scores it cannot
# trust, it does not fix them), so they count towards completeness, but every
# contribution says so and the score_range widens (BAND_PER_UNDER_REVIEW). Heat today
# measures roof and building cooling as much as cooling where people walk; it is being
# redefined as outdoor thermal comfort and recomputed (Geo-insights/measure_miner#37).
UNDER_REVIEW_LIST_VERSION = "owner-decision-2026-12-10"
UNDER_REVIEW_CRITERIA: dict[str, str] = {
    "heat": "heat score under review: it does not yet measure outdoor thermal comfort (cooling where people "
            "walk) and is being recomputed; roof measures are probably placed too high by it",
}

# A per-unit or per-metre measure_costs row is checked against the catalogue's own
# estimate (bgi_measures.capex_cost_estimate_per_m2). Despite the column's name, for
# every measure priced per unit or per metre on 2026-12-10 it holds that unit's price and
# equals the measure_costs row, except where the owner has since set a new price
# (tree-trench: 5,945 against a 2025 row of 1,500). A disagreement means the row may be
# stale, so neither number is shown as the price.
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
    rank: int = 0
    tier: int = 0


@dataclass
class Insufficient:
    measure: MeasureInput
    goal_completeness: float
    missing: list[str]
    reasons: list[str]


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


def score_measure(measure: MeasureInput, weights: Mapping[str, Weight]) -> Scored | Insufficient:
    """One measure's score, or the reason it cannot be ranked. Depends on nothing else."""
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
    goal_completeness = (sum(v.weight for v in goal_values if not v.imputed) / goal_weight) if goal_weight else 1.0
    if goal_completeness < MIN_GOAL_COMPLETENESS:
        missing = [v.criterion for v in goal_values if v.imputed]
        return Insufficient(measure, goal_completeness, missing,
                            [f"{v.criterion}: {v.note}" for v in goal_values if v.imputed])

    final = sum(v.contribution for v in values)
    completeness = sum(v.weight for v in values if not v.imputed)
    under_review = sum(v.weight for v in values if v.under_review)
    band = BAND_FLOOR + BAND_PER_MISSING * (1.0 - completeness) + BAND_PER_UNDER_REVIEW * under_review
    # V3's R: the criterion with the largest weighted regret; ties go to CRITERIA order.
    weakest = max(values, key=lambda v: v.weight * (100.0 - v.value)).criterion
    goal_score = (sum(v.contribution for v in goal_values) / goal_weight) if goal_weight else 0.0
    return Scored(measure, values, final, completeness, goal_completeness,
                  max(0.0, final - band), min(100.0, final + band), weakest, cost, goal_score)


def rank(measures: Iterable[MeasureInput], weights: Mapping[str, Weight]) -> RankOutcome:
    """Score every measure, order them and group them into tiers.

    Order: final score, then completeness (more real data first), then slug, so equal
    scores always come out the same way. A tier holds the measures whose score_range
    overlaps that of the tier's first (best) measure: their order within it is not
    meaningful given the uncertainty.
    """
    outcome = RankOutcome()
    for measure in measures:
        result = score_measure(measure, weights)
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
