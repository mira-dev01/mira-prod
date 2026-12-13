"""Price tiers for a recommendation list -- pure, no I/O.

When recommend_properties returns more options than can be read out one by one, the CODE groups them by price and
hands the model the groups: each tier's price range, how many properties it holds, and every property in order.
The model reads the tiers out; it never works out where one tier ends and the next begins, and never invents a
bucket (a model asked to "group these by price" will happily draw a different line every call).

How many options get which treatment is one decision, held here as named constants:

    up to PLAIN_LIST_MAX_OPTIONS         listed plainly, lowest price to highest
    up to TIER_LIST_MAX_OPTIONS          grouped into at most MAX_TIERS tiers, EVERY property named
    more than TIER_LIST_MAX_OPTIONS      a tier overview only (range, count, the first few names), then one
                                         narrowing question

Tiers are cut at the largest price gaps. Two properties with the same price are never split across tiers, and
each tier holds at least MIN_PER_TIER properties whenever the list is long enough for that.
"""

from collections.abc import Hashable, Sequence
from dataclasses import dataclass
from itertools import combinations
from typing import Literal, TypeVar

# Up to this many options: a plain list, lowest to highest price, same-price options merged into one sentence.
PLAIN_LIST_MAX_OPTIONS = 4
# Up to this many: every property named, grouped into price tiers. More than this: a tier overview only.
TIER_LIST_MAX_OPTIONS = 10
MAX_TIERS = 3
MIN_PER_TIER = 2
# In the overview, how many of a tier's properties (its lowest-priced) are named aloud.
OVERVIEW_NAMES_PER_TIER = 3

PresentationMode = Literal["list", "tiers", "overview"]

K = TypeVar("K", bound=Hashable)

_TIER_LABELS: dict[int, tuple[str, ...]] = {
    1: ("all in one price range",),
    2: ("lower end", "higher end"),
    3: ("lower end", "slightly higher", "higher end"),
}


def presentation_mode(option_count: int) -> PresentationMode:
    """How a list of this many qualifying options is spoken."""
    if option_count <= PLAIN_LIST_MAX_OPTIONS:
        return "list"
    if option_count <= TIER_LIST_MAX_OPTIONS:
        return "tiers"
    return "overview"


@dataclass(frozen=True)
class PriceTier:
    """One price tier: its range, its size and its members in ascending price order."""

    position: int  # 1 = lowest
    label: str
    low: float
    high: float
    keys: tuple  # the caller's own identifiers (property_ids), ascending price, ties in input order

    @property
    def count(self) -> int:
        return len(self.keys)


def _tier_label(position: int, tier_count: int) -> str:
    labels = _TIER_LABELS[min(tier_count, MAX_TIERS)]
    return labels[position - 1]


def _best_cuts(prices: list[float], cut_count: int) -> tuple[int, ...] | None:
    """The `cut_count` positions (a cut at p separates prices[p-1] from prices[p]) with the largest total price
    gap, such that every tier keeps at least MIN_PER_TIER members and no cut falls between equal prices.
    None when no such set of cuts exists. Ties between equally good sets go to the more even split, then to the
    earlier cuts, so the answer never depends on iteration luck."""
    n = len(prices)
    candidates = [p for p in range(MIN_PER_TIER, n - MIN_PER_TIER + 1) if prices[p] > prices[p - 1]]
    best: tuple | None = None
    best_cuts: tuple[int, ...] | None = None
    for cuts in combinations(candidates, cut_count):
        edges = (0, *cuts, n)
        sizes = [edges[i + 1] - edges[i] for i in range(len(edges) - 1)]
        if min(sizes) < MIN_PER_TIER:
            continue
        gap_total = sum(prices[p] - prices[p - 1] for p in cuts)
        score = (gap_total, -max(sizes), tuple(-p for p in cuts))
        if best is None or score > best:
            best, best_cuts = score, cuts
    return best_cuts


def build_price_tiers(items: Sequence[tuple[K, float]]) -> list[PriceTier]:
    """Group (key, price) pairs into at most MAX_TIERS price tiers, lowest first.

    Sorted by price (stable: equal prices keep their input order). Split at the largest price gaps, never between
    equal prices, with at least MIN_PER_TIER members per tier whenever there are enough items for that -- so 0 or 1
    items give no split, 2 to 5 items at most two tiers, 6 or more at most three, and a list priced all the same is
    one tier. Fewer tiers than the maximum come back when the prices will not support more."""
    ordered = sorted(items, key=lambda item: item[1])
    if not ordered:
        return []
    prices = [float(price) for _, price in ordered]
    n = len(ordered)

    cuts: tuple[int, ...] = ()
    for tier_target in range(min(MAX_TIERS, n // MIN_PER_TIER), 1, -1):
        found = _best_cuts(prices, tier_target - 1)
        if found is not None:
            cuts = found
            break

    edges = (0, *cuts, n)
    tier_count = len(edges) - 1
    return [
        PriceTier(
            position=i + 1,
            label=_tier_label(i + 1, tier_count),
            low=prices[edges[i]],
            high=prices[edges[i + 1] - 1],
            keys=tuple(key for key, _ in ordered[edges[i] : edges[i + 1]]),
        )
        for i in range(tier_count)
    ]


def same_price_groups(items: Sequence[tuple[K, float]]) -> list[list[K]]:
    """Consecutive runs of items with the same price (to the rupee), in ascending price order. A run of one is a
    property with a price of its own."""
    ordered = sorted(items, key=lambda item: item[1])
    groups: list[list[K]] = []
    last_price: int | None = None
    for key, price in ordered:
        rounded = round(price)
        if groups and rounded == last_price:
            groups[-1].append(key)
        else:
            groups.append([key])
        last_price = rounded
    return groups


def spoken_amount(amount: float) -> int:
    """A price rounded the way a person says it: the nearest 100 under 10,000, the nearest 1,000 from there up
    (32,330 -> 32,000, 38,160 -> 38,000, 5,830 -> 5,800)."""
    step = 100 if amount < 10_000 else 1_000
    return int(amount / step + 0.5) * step


def spoken_range(low: float, high: float) -> str:
    """"around ₹38,000" when both ends round to the same figure, otherwise "about ₹32,000 to ₹38,000"."""
    a, b = spoken_amount(low), spoken_amount(high)
    if a == b:
        return f"around ₹{a:,}"
    return f"about ₹{a:,} to ₹{b:,}"
