"""Runs the deterministic SQL query built by filter_builder.py, including
today's "widen to smaller units if nobody sleeps the full group" fallback.
Moved verbatim out of handle_recommend_properties (app/services/
tool_handlers.py) as part of splitting that function apart.
"""

from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.property import Property
from app.schemas.tool import RecommendPropertiesArgs
from app.services.property.retrieval.filter_builder import (
    apply_amenity_boost,
    apply_guest_count_filter,
    apply_landmark_boost,
    apply_premium_boost,
)

# The most properties one search pulls in -- a SAFETY CEILING on pricing work for a very large portfolio
# (evaluate_stay_prices is 2 DB queries + cached-rate lookups), not a limit on what the guest is offered. Every
# property that passes the filters is a candidate, cheapest first, up to this many; the orchestrator logs a warning
# and tells the model when the ceiling was hit so a truncated list is never presented as the whole portfolio.
MAX_CANDIDATES = 50


async def run_sql_search(
    db: AsyncSession,
    base_stmt: Select,
    args: RecommendPropertiesArgs,
    amenity_weights: dict[str, float] | None = None,
    candidate_pool: int | None = None,
) -> tuple[list[Property], str]:
    """Returns (properties, combo_note) -- combo_note is a non-empty string
    only when the small-units fallback fired (no single property sleeps the
    full requested group, so smaller units are suggested for combining).

    Every property that passes the filters comes back (cheapest base price first), up to candidate_pool -- or
    MAX_CANDIDATES when not given. There is no longer a "top 3" trim anywhere: the orchestrator prices the
    candidates, applies the budget, and the presentation layer (price_tiers.py) decides how the whole list is
    spoken."""
    stmt = apply_guest_count_filter(base_stmt, args)
    pool_size = candidate_pool if candidate_pool is not None else MAX_CANDIDATES
    stmt = stmt.order_by(Property.base_price.asc()).limit(pool_size)
    properties = list((await db.scalars(stmt)).all())

    combo_note = ""
    if not properties and args.num_guests is not None:
        # No single property sleeps the whole group -- fall back to smaller
        # units (same location/budget filters, just without the guest-count
        # cutoff) instead of a flat "nothing found", so the model can suggest
        # booking two units together to cover the group. Hosts with several
        # small 1BHKs at the same property (e.g. the Pause Project in Siolim)
        # routinely accommodate larger groups exactly this way.
        fallback_stmt = base_stmt.order_by(Property.base_price.asc()).limit(pool_size)
        properties = list((await db.scalars(fallback_stmt)).all())
        if properties:
            combo_note = (
                f" None of these sleep all {args.num_guests} guests alone -- since they're separate units, "
                "suggest the guest book two of them together to cover the group."
            )

    properties = apply_landmark_boost(properties, args.near_landmark)
    properties = apply_premium_boost(properties, args.more_premium_than_shown)
    # Amenity boost runs LAST. It only RE-ORDERS (most requested amenities first, price order kept among equals);
    # it never drops a property, and nothing is trimmed after it any more. Never applied on the combo-fallback path
    # (args.num_guests set AND combo_note fired) -- that path's list already carries its own meaning ("combine
    # these").
    if args.required_amenities and not combo_note:
        properties = apply_amenity_boost(properties, args.required_amenities, amenity_weights)

    return properties, combo_note
