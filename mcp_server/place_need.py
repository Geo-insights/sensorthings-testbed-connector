"""rank-v3's place part: what a place's climate facts do to the ranking, with no I/O.

Owner decision 2026-12-12: the order of rank_measures differs per place (until then it was the
same everywhere). Two effects, both bounded and both shown in the answer:

1. Need. Where it is hotter, floods more or has fewer trees than elsewhere in the country, the
   criterion that answers that need weighs more. n is the place's national percentile as a share
   (0-1); the criterion's weight is multiplied by NEED_FACTOR ** (2n - 1), so by 0.667 to 1.5 and
   by exactly 1 in the median buurt. All weights are then scaled to 1 again. Drought and cost have
   no need data and keep their weight. The criterion of the caller's goal is never lowered: a low
   local need must not mute the question that was asked.
2. Space. A measure that has to be built in paving (or in open ground) loses up to SURFACE_POINTS
   where that is scarcer than in the median buurt. It is a deduction only: it never lifts a
   measure and never removes one. SURFACE_POINTS is divided by the same total as the weights;
   with a fixed deduction, a higher need could lower a measure that answers it.

The facts come from bgi_catalog.mcp_place_need (platform migration 074): eight indicators per CBS
buurt with their percentile among the buurten with 50 residents or more, or for a municipality the
mean over its buurten weighted by residents. The percentiles are computed when the data is loaded,
never per call. Without data every multiplier is 1 and nothing is deducted: the plain order.

Protected areas are not part of this: they stay information only (owner decision 2026-12-10).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

from mcp_server.ranking import RankOutcome, Weight, number

# The same as ranking.GOAL_BOOST on purpose: a place counts at most as much as a goal the caller
# asks for, and a criterion a profile weighs 3x always stays ahead of one it weighs 1x.
NEED_FACTOR = 1.5
# The fixed part of score_range is +/- 5, so 10 points is about one tier.
SURFACE_POINTS = 10.0

# criterion -> (indicator, whether a high value means a high need). The need is the mean of the
# percentiles that are known. Two heat maps, because each alone misleads: PET alone puts Zeeland
# farmland above the centre of Rotterdam, the urban heat island alone ignores shade. Sealed
# ground makes the run-off; the cloudburst model says where it ends up against buildings.
NEED_INDICATORS: dict[str, tuple[tuple[str, bool], ...]] = {
    "heat": (("pet_mean_c", True), ("uhi_mean_c", True)),
    "flood": (("sealed_pct", True), ("rain_flooded_buildings_pct", True)),
    "biodiversity": (("canopy_pct", False),),
}

Surface = Literal["paved", "open_ground"]
SURFACE_INDICATORS: dict[Surface, str] = {"paved": "paved_pct", "open_ground": "open_ground_pct"}
# % of the land in the median inhabited buurt (13,074 buurten; 32.6 and 51.9 in the data of
# 2026-12-09). Frozen per methodology version, like ranking.REFERENCE_VALUES.
SURFACE_REFERENCE: dict[Surface, float] = {"paved": 33.0, "open_ground": 52.0}

# Where a measure has to be built. A list of this methodology, to be signed off by the owner; a
# measure in neither list has no surface term. Every measure the catalogue can rank is named in
# one of the three (tests/test_mcp_place_need.py), so a new one needs a decision.
SURFACE_LIST_VERSION = "draft-2026-12-12"
MEASURE_SURFACE: dict[str, Surface] = {
    # Replaces paving or stands in the street's paving.
    **dict.fromkeys((
        "bioswale-street", "climate-adaptive-street", "depaved-garden", "grass-paver-grid",
        "permeable-parking", "permeable-pavement", "stormwater-planter", "tree-trench", "water-square",
    ), "paved"),
    # Needs unpaved, unbuilt land of its own.
    **dict.fromkeys((
        "blue-green-corridor", "community-garden", "constructed-wetland", "pocket-park", "pollinator-meadow",
        "rain-garden", "retention-pond", "urban-food-forest", "wadi-infiltration-swale",
    ), "open_ground"),
}
NO_SURFACE = frozenset({
    # On or in a building, or under any surface.
    "blue-roof", "extensive-green-roof", "green-wall-facade", "infiltration-crate-tank", "intensive-green-roof",
    "rainwater-harvesting-tank", "sedum-moss-roof-lightweight", "underground-water-storage",
    # Fits in paving and in a green verge alike.
    "bioretention-cell", "street-trees-large-canopy",
    # Needs something this data does not hold: a bus stop, an existing ditch or canal.
    "canal-ditch-restoration", "green-bus-stop",
})


@dataclass(frozen=True)
class Indicator:
    code: str
    label: str
    value: float | None
    unit: str
    percentile: float | None  # 0-100 among inhabited buurten; for a municipality the mean over residents
    p10: float | None
    p90: float | None
    residents_covered: float | None
    source: str
    dataset_version: str


@dataclass(frozen=True)
class Place:
    level: Literal["buurt", "gemeente"]
    area_code: str
    area_name: str | None
    buurt_count: int | None
    residents: int | None
    indicators: Mapping[str, Indicator]


@dataclass(frozen=True)
class Need:
    """The place's need for one criterion: percentile 0-100 (50 = the median buurt), None = no data."""

    criterion: str
    percentile: float | None
    based_on: tuple[str, ...]
    multiplier: float
    raised_to_goal: bool = False  # the need is below the median, but it is the caller's goal


@dataclass(frozen=True)
class SurfaceTerm:
    surface: Surface
    share: float  # % of the land in this place
    reference: float
    points: float  # 0 or negative

    @property
    def note(self) -> str:
        kind = "paved ground" if self.surface == "paved" else "open ground (not paved, not built on)"
        scarce = "scarcer than" if self.points < 0 else "no scarcer than"
        return (f"needs {kind}: {self.share:.0f}% of the land here, {scarce} in the median Dutch buurt "
                f"({self.reference:.0f}%)")


def parse(rows: Iterable[Mapping[str, Any]]) -> Place | None:
    """The rows of bgi_catalog.mcp_place_need, or None when it found no place or has no values."""
    rows = list(rows)
    head = rows[0] if rows else {}
    if head.get("level") not in ("buurt", "gemeente") or not head.get("area_code"):
        return None
    indicators: dict[str, Indicator] = {}
    for r in rows:
        code = r.get("indicator")
        if not code or (number(r.get("value")) is None and number(r.get("pct")) is None):
            continue
        source = ", ".join(str(r[k]) for k in ("source", "licence") if r.get(k))
        indicators[str(code)] = Indicator(
            str(code), str(r.get("label") or code), number(r.get("value")), str(r.get("unit") or ""),
            number(r.get("pct")), number(r.get("pct_p10")), number(r.get("pct_p90")),
            number(r.get("residents_covered")), source, str(r.get("dataset_version") or ""))
    if not indicators:
        return None
    count, residents = number(head.get("buurt_count")), number(head.get("residents"))
    return Place(head["level"], str(head["area_code"]), head.get("area_name"),
                 int(count) if count is not None else None, int(residents) if residents is not None else None,
                 indicators)


def needs(place: Place | None, goal: str | None = None) -> dict[str, Need]:
    """The need per criterion that has need data at all; a missing value is neutral, not low."""
    out: dict[str, Need] = {}
    for criterion, parts in NEED_INDICATORS.items():
        known = []
        for code, high_is_need in parts:
            indicator = place.indicators.get(code) if place else None
            if indicator is not None and indicator.percentile is not None:
                pct = min(100.0, max(0.0, indicator.percentile))
                known.append((code, pct if high_is_need else 100.0 - pct))
        if not known:
            out[criterion] = Need(criterion, None, (), 1.0)
            continue
        percentile = sum(p for _, p in known) / len(known)
        multiplier = NEED_FACTOR ** (2 * percentile / 100 - 1)
        raised = criterion == goal and multiplier < 1
        out[criterion] = Need(criterion, percentile, tuple(c for c, _ in known), 1.0 if raised else multiplier, raised)
    return out


def localise(weights: Mapping[str, Weight], local: Mapping[str, Need]) -> tuple[dict[str, Weight], float]:
    """(the weights of this place, the total they were divided by). No need data: the weights as they were."""
    factors = {c: local[c].multiplier if c in local else 1.0 for c in weights}
    if all(f == 1.0 for f in factors.values()):
        return dict(weights), 1.0
    total = sum(w.weight * factors[c] for c, w in weights.items())
    return {c: replace(w, weight=w.weight * factors[c] / total, plain=w.weight, multiplier=factors[c])
            for c, w in weights.items()}, total


def surface_terms(place: Place | None, total: float) -> dict[str, SurfaceTerm]:
    """slug -> its surface term, for the measures that need a surface whose share is known here."""
    if place is None:
        return {}
    by_surface: dict[str, SurfaceTerm] = {}
    for surface, code in SURFACE_INDICATORS.items():
        indicator = place.indicators.get(code)
        if indicator is None or indicator.value is None:
            continue
        reference = SURFACE_REFERENCE[surface]
        scarcity = 1.0 - min(1.0, max(0.0, indicator.value) / reference)
        by_surface[surface] = SurfaceTerm(surface, indicator.value, reference,
                                          -SURFACE_POINTS / total * scarcity if scarcity else 0.0)
    return {slug: by_surface[s] for slug, s in MEASURE_SURFACE.items() if s in by_surface}


def data_status(place: Place | None) -> Literal["used", "partly_used", "no_data"]:
    """Whether every need and every surface share was known."""
    if place is None:
        return "no_data"
    wanted = {c for parts in NEED_INDICATORS.values() for c, _ in parts}
    known = {c for c in wanted if (i := place.indicators.get(c)) is not None and i.percentile is not None}
    shares = {c for c in SURFACE_INDICATORS.values()
              if (i := place.indicators.get(c)) is not None and i.value is not None}
    if not known and not shares:
        return "no_data"
    return "used" if known == wanted and len(shares) == len(SURFACE_INDICATORS) else "partly_used"


def effect(here: RankOutcome, plain: RankOutcome, top: int = 10) -> str:
    """One sentence on what the place changed in the top of the order."""
    a, b = [s.measure.key for s in here.ranked][:top], [s.measure.key for s in plain.ranked][:top]
    entered, left = [k for k in a if k not in b], [k for k in b if k not in a]
    if entered:
        return (f"The place changes the top {len(a)}: in: {', '.join(entered)}; out: {', '.join(left)}. "
                "rank_without_place shows how far each measure moved")
    if a != b:
        return (f"The top {len(a)} holds the same measures as without the place, in a different order; "
                "neighbours with nearly equal scores may have swapped")
    return f"The top {len(a)} is the same as without the place"

