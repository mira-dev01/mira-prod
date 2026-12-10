"""A tight price band for what Mira says out loud -- pure, no I/O (R10, S1).

A guest who says "cheap", "around 3k" or "15,000" wants options that sit together near ONE price, not a
spread from 2,100 to 15,800. The budget filter (budget.py) still decides which properties are ELIGIBLE;
this module only decides which of the eligible ones are spoken together, and the band they sit in. The
band reaches the model as a fact in the tool result, never something it works out.

The spread is a proposed default held as named constants (not a host setting): ~500 rupees up to 5,000,
10% of the anchor price above that.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal, TypeVar

BAND_SPREAD_FLAT = 500.0
BAND_FLAT_LIMIT = 5000.0
BAND_SPREAD_PCT = 0.10

BandSource = Literal["derived_cheap", "derived_premium", "stated_ceiling", "stated_around"]
PriceIntent = Literal["cheap", "premium"]

T = TypeVar("T")


def coerce_price_intent(value: object) -> PriceIntent | None:
    """The tool arg is a plain string the model fills in: map what it sent onto the two real values and
    treat anything else as "no intent" (never raise mid-call)."""
    if not isinstance(value, str):
        return None
    word = value.strip().lower().replace("-", " ").replace("_", " ")
    if word in {"cheap", "budget", "low", "cheapest", "affordable", "sasta", "low budget"}:
        return "cheap"
    if word in {"premium", "best", "luxury", "high end", "top", "expensive"}:
        return "premium"
    return None


def spread_for(anchor: float) -> float:
    """How far from the anchor price an option may sit and still be spoken in the same breath."""
    return BAND_SPREAD_FLAT if anchor <= BAND_FLAT_LIMIT else round(anchor * BAND_SPREAD_PCT, 2)


@dataclass(frozen=True)
class PriceBand:
    floor: float
    ceil: float
    source: BandSource
    # How many eligible properties had a usable price, and how many sit in the band: for the log line.
    eligible: int = 0
    in_band: int = 0


def choose_in_band(
    candidates: Sequence[T],
    price_of: Callable[[T], float],
    source: BandSource,
    target: float | None = None,
    limit: int = 3,
) -> tuple[list[T], PriceBand | None]:
    """The options to speak together (at most `limit`, best first) and the band they sit in.

    `candidates` are already eligible (they passed the budget filter) and in the order they were ranked.
    `price_of` is the price in the guest's own basis. A candidate with no usable price (<= 0) is never
    banded. With nothing priced there is no band: the caller keeps its own order.

      derived_cheap    "cheap" with no figure: the cheapest eligible price is the anchor, the band runs up
                       from it; cheapest first.
      derived_premium  the priciest is the anchor, the band runs down from it; priciest first.
      stated_ceiling   "under X" / a plain X: the dearest eligible price (closest to X from below) is the
                       anchor, the band runs down from it; closest to X first.
      stated_around    "around X": the band runs either side of X (or of the nearest eligible price when
                       nothing is within reach of X); nearest X first.
    """
    priced = [(i, c, price_of(c)) for i, c in enumerate(candidates)]
    priced = [row for row in priced if row[2] > 0]
    if not priced:
        return list(candidates)[:limit], None

    if source == "derived_cheap":
        anchor = min(p for _, _, p in priced)
        low, high = anchor, anchor + spread_for(anchor)
        key = lambda row: (row[2], row[0])  # noqa: E731
    elif source in ("derived_premium", "stated_ceiling"):
        anchor = max(p for _, _, p in priced)
        low, high = anchor - spread_for(anchor), anchor
        key = lambda row: (-row[2], row[0])  # noqa: E731
    else:  # stated_around
        centre = target if target is not None else sum(p for _, _, p in priced) / len(priced)
        key = lambda row: (abs(row[2] - centre), row[2], row[0])  # noqa: E731
        low, high = centre - spread_for(centre), centre + spread_for(centre)
        if not any(low <= p <= high for _, _, p in priced):
            # Nothing within reach of the figure itself: centre on the nearest eligible price instead.
            anchor = min((p for _, _, p in priced), key=lambda p: (abs(p - centre), p))
            low, high = anchor - spread_for(anchor), anchor + spread_for(anchor)

    inside = sorted((row for row in priced if low <= row[2] <= high), key=key)
    band = PriceBand(floor=round(max(low, 0.0), 2), ceil=round(high, 2), source=source,
                     eligible=len(priced), in_band=len(inside))
    return [c for _, c, _ in inside][:limit], band
