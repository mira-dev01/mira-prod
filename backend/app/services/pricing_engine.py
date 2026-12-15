"""Tier 1 pricing (get_pricing) + a simple, rule-based Tier 3 negotiation
stub (negotiate_rate). The full PriceLabs/competitor-monitoring negotiation
engine described in the spec is Tier 3 (weeks 13-20) and intentionally not
built here — this gives the tool a real, useful response in the meantime.
"""

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.integrations import redis_client
from app.integrations.searchapi_client import (
    fetch_listing_total_price,
    fetch_property_coordinates,
    nightly_rate_cache_key,
)
from app.models.guest_profile import GuestProfile
from app.models.negotiation_rule import NegotiationRule
from app.models.pricing_rule import PricingRule
from app.models.property import Property
from app.models.user import User
from app.services import guest_booking_service, negotiation_policy
from app.utils import background

if TYPE_CHECKING:
    from app.voice.conversation_state import NegotiationEvent

logger = logging.getLogger(__name__)

MAX_NEGOTIATION_DISCOUNT_PERCENT = 15.0


@dataclass
class PriceBreakdown:
    nights: int
    base_total: float
    discount_percent: float
    discount_amount: float
    total: float
    per_night_avg: float
    # Phase 6 (Negotiation engine): flat rupee fees, quoted only when the
    # guest explicitly asked for early check-in/late checkout (see
    # tool_handlers.handle_get_pricing) -- never volunteered, and never
    # folded into base_total/discount_amount/total above, since those three
    # fields are read by existing callers (e.g. the /pricing/quote dashboard
    # endpoint, tests) that must keep seeing exactly today's stay-price math
    # regardless of whether a fee applies. 0.0 (not None) when no fee
    # applies/was requested, so callers can always do arithmetic on this
    # without a None-check -- same "additive field, harmless default"
    # discipline as every other PriceBreakdown field.
    early_checkin_fee: float = 0.0
    late_checkout_fee: float = 0.0
    # Vague-timeline pricing: True only when this breakdown was computed from
    # nights alone (no exact check_in/check_out) -- see calculate_price's own
    # docstring. Always base_price*nights math in that case, never a live
    # Airbnb fetch (there are no real dates to fetch a rate FOR), so the
    # guest-facing summary must say so and caveat it as an estimate rather
    # than presenting it with the same confidence as a dates-anchored quote.
    is_estimate: bool = False
    # Exact dates were asked on an Airbnb-smart-priced property but the live
    # rate could not be fetched in time, so this figure is the static
    # base_price (is_estimate is also True so a payment link is never sent
    # off it). Distinct from the nights-only case above because the guest DID
    # give exact dates -- the spoken caveat differs.
    live_rate_unavailable: bool = False
    # SPACEZ ONLY: the line-by-line bill (spacez_stay_bill.to_dict) when the property has full booking terms. Then `total`
    # is what the guest PAYS in full (total reservation + GST + pickup), the one number to say aloud.
    bill: dict | None = None
    # The host's advance and the balance on `total`, in whole rupees, worked out in code
    # (app/services/quote_money.py) from the host's advance_payment_percent -- or, for a Spacez villa, taken from
    # its bill's split payment. None = the host defines no advance, so none is ever spoken.
    advance: int | None = None
    balance: int | None = None


async def _approved_negotiation_rules(db: AsyncSession, host_id: uuid.UUID | None) -> list[NegotiationRule]:
    """Fail-closed, same discipline as _get_host_negotiation_policy below --
    any lookup failure (no host_id, DB error) returns an empty list rather
    than blocking/erroring calculate_price/negotiate_rate, which run live
    mid-call."""
    if host_id is None:
        return []
    try:
        return list(
            (
                await db.scalars(
                    select(NegotiationRule).where(
                        NegotiationRule.host_id == host_id,
                        NegotiationRule.status == "approved",
                    )
                )
            ).all()
        )
    except Exception:
        logger.exception("Negotiation rule lookup failed for host_id=%s -- ignoring", host_id)
        return []


async def has_repeat_guest_discount(db: AsyncSession, host_id: uuid.UUID | None) -> bool:
    """Whether this host's approved policy includes a discount_repeat_guest
    rule -- the only way a returning guest ever gets a loyalty discount (see
    negotiate_rate). The prompt uses this to decide whether a guest's past
    stays are worth telling the model about at all."""
    rules = await _approved_negotiation_rules(db, host_id)
    return any(rule.rule_type == "discount_repeat_guest" for rule in rules)


async def _approved_property_pricing_rules(
    db: AsyncSession, host_id: uuid.UUID | None, property_id: uuid.UUID
) -> list[NegotiationRule]:
    """The stay-pricing subset of a host's approved negotiation rules that
    apply to this specific property. Filters property_ids in Python once
    fetched (not a JSONB containment WHERE clause) -- same reasoning
    filter_builder.matches_landmark already documents for its own
    small-per-host-candidate-set matching: no performance reason to push
    this into fragile JSONB-path SQL when the candidate set (one host's
    approved rules) is tiny. Unlike the host-wide discount_* trigger types
    (see _get_host_negotiation_policy), stay-pricing rule types always
    require an explicit, host-picked property match -- an empty
    property_ids here means "matches nothing yet," not "matches everything."
    """
    property_id_str = str(property_id)
    return [
        rule
        for rule in await _approved_negotiation_rules(db, host_id)
        if property_id_str in (rule.property_ids or [])
    ]


def _condition_number(condition: dict, key: str) -> float | None:
    """Safely reads a numeric value out of a NegotiationRule/PricingRule's
    free-form JSONB condition -- condition is host-editable (directly via
    PATCH, not just LLM-parsed), so a malformed value (e.g. condition={"fee":
    "free"} from a bad client/edit) must never reach a bare float()/comparison
    call on the live calculate_price/negotiate_rate/check_calendar path.
    Returns None (treated as "this rule doesn't apply") on anything
    non-numeric, same fail-closed discipline _approved_property_pricing_rules
    already applies to the DB lookup itself, extended to cover the values
    once fetched."""
    value = condition.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _best_length_of_stay_offer(
    pricing_rules: list[PricingRule], property_negotiation_rules: list[NegotiationRule], nights: int
) -> tuple[float, int | None]:
    """The best automatic length-of-stay discount for a stay of `nights`,
    as (percent, the winning rule's min_nights threshold). Pure -- shared by
    calculate_price (one property) and evaluate_stay_prices (a batch), so
    the discount rules live in exactly one place. pricing_rules are this
    property's active PricingRule(rule_type="length_of_stay") rows;
    property_negotiation_rules are the host's approved NegotiationRules that
    name this property (see _approved_property_pricing_rules)."""
    best, best_min_nights = 0.0, None
    for rule in pricing_rules:
        min_nights = rule.condition.get("min_nights") if isinstance(rule.condition, dict) else None
        if min_nights is not None and nights >= min_nights and float(rule.discount_percent) > best:
            best, best_min_nights = float(rule.discount_percent), int(min_nights)

    for rule in property_negotiation_rules:
        if rule.rule_type != "length_of_stay" or rule.discount_percent is None or not isinstance(rule.condition, dict):
            continue
        min_nights = _condition_number(rule.condition, "min_nights")
        if min_nights is not None and nights >= min_nights and float(rule.discount_percent) > best:
            best, best_min_nights = float(rule.discount_percent), int(min_nights)
    return best, best_min_nights


async def _length_of_stay_discount_percent(
    db: AsyncSession, property_id: uuid.UUID, nights: int, host_id: uuid.UUID | None = None
) -> float:
    rules = (
        await db.scalars(
            select(PricingRule).where(
                PricingRule.property_id == property_id,
                PricingRule.rule_type == "length_of_stay",
                PricingRule.active.is_(True),
            )
        )
    ).all()
    percent, _ = _best_length_of_stay_offer(
        list(rules), await _approved_property_pricing_rules(db, host_id, property_id), nights
    )
    return percent


def _stay_totals(
    base_price: float, nights: int, live_total: float | None, discount_percent: float
) -> tuple[float, float, float]:
    """(base_total, discount_amount, total) -- the one place a stay total is
    computed: the live/cached total when there is one, else base_price *
    nights, minus the automatic discount."""
    base_total = round(live_total, 2) if live_total is not None else round(base_price * nights, 2)
    discount_amount = round(base_total * discount_percent / 100, 2)
    return base_total, discount_amount, round(base_total - discount_amount, 2)


def _static_stay_total(property_: Property, check_in: date | None, check_out: date | None, nights: int | None) -> float | None:
    """The stay total from the host's own rates when the property has "weekend rate differs" on: Friday and
    Saturday nights cost weekend_price, every other night base_price. None when the toggle is off, there is
    no weekend price, or no exact dates (a nights-only quote has no way to know which nights are weekend) --
    the caller then uses base_price * nights exactly as it always did."""
    if not property_.weekend_rate_enabled or not property_.weekend_price or float(property_.weekend_price) <= 0:
        return None
    if check_in is None or check_out is None or check_out <= check_in:
        return None
    weekend_price = float(property_.weekend_price)
    base_price = float(property_.base_price)
    total = 0.0
    for offset in range((check_out - check_in).days):
        night = check_in + timedelta(days=offset)
        total += weekend_price if night.weekday() in (4, 5) else base_price  # Friday = 4, Saturday = 5
    return round(total, 2)


def _stay_includes_weekend_night(check_in: date, check_out: date) -> bool:
    """A stay "includes a weekend" if any night actually slept (check_in
    inclusive, check_out exclusive -- the same [check_in, check_out) range
    every other date-range check in this codebase uses) is a Friday or
    Saturday. Friday=4, Saturday=5 (date.weekday()'s Monday=0 convention)."""
    nights = (check_out - check_in).days
    return any((check_in + timedelta(days=i)).weekday() in (4, 5) for i in range(nights))


async def minimum_stay_nights_violation(
    db: AsyncSession,
    host_id: uuid.UUID | None,
    property_id: uuid.UUID,
    check_in: date | None,
    check_out: date | None,
    nights: int | None = None,
) -> int | None:
    """Returns the strictest applicable minimum-nights requirement if the
    requested stay is below it, else None. Read by tool_handlers.
    handle_check_calendar ALONGSIDE its existing flat Property.minimum_nights
    check (this never replaces that check -- it only adds a second,
    conditional floor a host can configure via the AI Training/Pricing page,
    same "additive, host-opt-in, zero rules configured = zero behavior
    change" guarantee every other rule type in this module follows).
    weekend_min_nights only applies when the stay actually includes a Friday
    or Saturday night -- a host with no such rule, or a guest whose stay is
    purely weekday, sees no change at all.

    Vague-timeline pricing: check_in/check_out are None and nights is set
    instead for a nights-only get_pricing/negotiate_rate call (no exact
    dates yet -- see calculate_price's own docstring). general_min (a flat
    min_nights floor) is date-position-independent, so it still applies in
    that case. weekend_min_nights genuinely cannot be evaluated without real
    calendar dates (there's no way to know whether a vague window includes a
    Friday/Saturday), so it's simply skipped when check_in/check_out are
    unset -- handle_check_calendar's own re-check with the guest's eventual
    exact dates is what actually enforces it, same as it always has."""
    resolved_nights = (check_out - check_in).days if check_in is not None and check_out is not None else nights
    strictest: float | None = None
    for rule in await _approved_property_pricing_rules(db, host_id, property_id):
        if rule.rule_type != "minimum_stay_nights" or not isinstance(rule.condition, dict):
            continue
        general_min = _condition_number(rule.condition, "min_nights")
        if general_min is not None and resolved_nights < general_min:
            strictest = general_min if strictest is None else max(strictest, general_min)
        if check_in is not None and check_out is not None:
            weekend_min = _condition_number(rule.condition, "weekend_min_nights")
            if (
                weekend_min is not None
                and resolved_nights < weekend_min
                and _stay_includes_weekend_night(check_in, check_out)
            ):
                strictest = weekend_min if strictest is None else max(strictest, weekend_min)
    return int(strictest) if strictest is not None else None


async def _flat_fee(
    db: AsyncSession, host_id: uuid.UUID | None, property_id: uuid.UUID, rule_type: str
) -> float:
    """early_checkin_fee/late_checkout_fee -- flat rupee amounts, condition
    shape {"fee": N}. Takes the max if a host somehow has more than one
    approved rule of the same type for a property (shouldn't normally
    happen via the UI, but never silently pick an arbitrary one)."""
    best = 0.0
    for rule in await _approved_property_pricing_rules(db, host_id, property_id):
        if rule.rule_type != rule_type or not isinstance(rule.condition, dict):
            continue
        fee = _condition_number(rule.condition, "fee")
        if fee is not None:
            best = max(best, fee)
    return best


async def _sum_cached_nightly_rates(listing_id: str, check_in: date, check_out: date) -> float | None:
    """Tries the daily cache-warm job's rolling near-term window first (see
    smart_pricing_service.refresh_live_pricing_cache) -- if every night in
    [check_in, check_out) has a cached rate, sums them for an instant
    answer with zero live API calls and none of the latency a mid-call
    fetch adds. Returns None the moment any single night is missing from
    cache (a request outside the cached window, or a night that failed to
    resolve when the job ran), so calculate_price knows to fall through to
    a live fetch for the full range rather than quoting a partial total."""
    nights = (check_out - check_in).days
    total = 0.0
    for i in range(nights):
        night = check_in + timedelta(days=i)
        cached = await redis_client.cache_get_json(nightly_rate_cache_key(listing_id, night))
        if cached is None:
            return None
        total += cached
    return round(total, 2)


@dataclass(frozen=True)
class _LiveTotal:
    """Outcome of one live-rate resolution. `coordinates` is set only when
    this run had to look the listing's GPS position up (so it can be saved
    on the Property and never fetched again)."""

    total: float | None
    coordinates: tuple[float, float] | None = None


# One resolution per (listing, dates) at a time: a guest asking the same
# pricing question again while the first lookup is still running joins it
# instead of spending a second SearchApi request on the same question.
_LIVE_INFLIGHT: dict[tuple, "asyncio.Task[_LiveTotal]"] = {}


async def _live_total_for_dates(
    listing_id: str, latitude: float | None, longitude: float | None, check_in: date, check_out: date
) -> _LiveTotal:
    """Cache of pre-fetched nightly rates first, else coordinates (if not yet
    known) + one live per-listing price lookup. Pure I/O on primitives -- it
    touches no ORM object or request-scoped DB session, because it can
    outlive the call that started it (see _live_total_within_budget)."""
    cached_total = await _sum_cached_nightly_rates(listing_id, check_in, check_out)
    if cached_total is not None:
        return _LiveTotal(cached_total)

    new_coordinates: tuple[float, float] | None = None
    if latitude is None or longitude is None:
        # A listing's location doesn't change, so this is a one-time cost per
        # property -- persisted by the caller. A plain city search does NOT
        # reliably include a specific listing (see searchapi_client), which
        # is why the price lookup needs these coordinates.
        new_coordinates = await fetch_property_coordinates(listing_id)
        if new_coordinates is None:
            return _LiveTotal(None)
        latitude, longitude = new_coordinates

    total = await fetch_listing_total_price(float(latitude), float(longitude), listing_id, check_in, check_out)
    return _LiveTotal(total, new_coordinates)


async def _persist_coordinates(property_id: uuid.UUID, lookup: "asyncio.Task[_LiveTotal]") -> None:
    """Saves coordinates a timed-out lookup eventually learned, on its OWN
    short session (the request's session is long gone by then), so the next
    pricing question for this property doesn't pay for that lookup again."""
    try:
        # The lookup is usually still running when a timeout hands it to us:
        # wait for it (it has its own HTTP timeouts, so this is bounded)
        # rather than reading a result that doesn't exist yet.
        await asyncio.wait([lookup])
        result = lookup.result()
        if result.coordinates is None:
            return
        from app.database import AsyncSessionLocal

        async with AsyncSessionLocal() as session:
            row = await session.get(Property, property_id)
            if row is not None and row.airbnb_latitude is None:
                row.airbnb_latitude, row.airbnb_longitude = result.coordinates
                await session.commit()
    except Exception:
        logger.debug("Could not persist coordinates from a late live-price lookup", exc_info=True)


async def _live_total_within_budget(
    db: AsyncSession, property_: Property, check_in: date, check_out: date
) -> tuple[float | None, bool]:
    """Resolves a live rate for these exact dates, but never makes the guest
    wait longer than settings.live_pricing_budget_seconds for it.

    Returns (total_or_None, timed_out). On a timeout the lookup is NOT
    cancelled: it keeps running in the background (a SearchApi request is
    already paid for), populates the Redis cache when it lands, and saves any
    coordinates it learned -- so the guest's next question about the same
    dates is answered instantly and exactly. The caller falls back to the
    static base_price (marked as an estimate) for THIS answer. Never raises:
    any failure is simply "no live rate".
    """
    listing_id = property_.airbnb_listing_id
    key = (listing_id, check_in, check_out)
    task = _LIVE_INFLIGHT.get(key)
    if task is None or task.done():
        task = asyncio.ensure_future(
            _live_total_for_dates(listing_id, property_.airbnb_latitude, property_.airbnb_longitude, check_in, check_out)
        )
        _LIVE_INFLIGHT[key] = task

        def _forget(finished: "asyncio.Task[_LiveTotal]", _key=key) -> None:
            if _LIVE_INFLIGHT.get(_key) is finished:
                _LIVE_INFLIGHT.pop(_key, None)
            if not finished.cancelled():
                finished.exception()  # mark retrieved; failures are handled by callers

        task.add_done_callback(_forget)

    try:
        result = await asyncio.wait_for(asyncio.shield(task), timeout=settings.live_pricing_budget_seconds)
    except asyncio.TimeoutError:
        logger.warning(
            "live_pricing_budget_exceeded property_id=%s listing_id=%s budget_s=%.1f -- quoting the static rate "
            "now; the lookup finishes in the background and warms the cache",
            property_.id,
            listing_id,
            settings.live_pricing_budget_seconds,
        )
        background.spawn(_persist_coordinates(property_.id, task))
        return None, True
    except Exception:
        logger.warning("live_pricing_lookup_failed property_id=%s", property_.id, exc_info=True)
        return None, False

    if result.coordinates is not None and property_.airbnb_latitude is None:
        property_.airbnb_latitude, property_.airbnb_longitude = result.coordinates
        await db.commit()
    return result.total, False


async def calculate_price(
    db: AsyncSession,
    property_: Property,
    check_in: date | None,
    check_out: date | None,
    apply_discounts: bool = True,
    host_id: uuid.UUID | None = None,
    requested_early_checkin: bool = False,
    requested_late_checkout: bool = False,
    nights: int | None = None,
    window_start: date | None = None,
) -> PriceBreakdown:
    """host_id/requested_early_checkin/requested_late_checkout (Phase 6,
    Negotiation engine) are all optional and default to no-ops -- every
    existing call site (the /pricing/quote dashboard endpoint, negotiate_rate
    below) keeps its exact current behavior unless it explicitly opts in.
    host_id is required for length_of_stay/early_checkin_fee/late_checkout_fee
    to read NegotiationRule at all (see _approved_property_pricing_rules) --
    omitting it simply means "no host-authored rules apply," never an
    error, matching this module's existing fail-closed discipline.

    Vague-timeline pricing: check_in/check_out are None and nights is set
    instead when a guest has only given an approximate stay length ("3
    nights, first week of October"), not exact dates yet -- see
    GetPricingArgs/NegotiateRateArgs' own docstrings and GOLDEN_RULES' vague-
    timeline pricing rule. window_start (optional) is the guest's own loose
    start-of-window estimate (e.g. "first week of October" -> Oct 1) -- used
    ONLY as a cache probe, never as a real check_in: if the daily cache-warm
    job (smart_pricing_service.refresh_live_pricing_cache, 7-day rolling
    window from today) happens to already have every night in
    [window_start, window_start+nights) cached, that real near-term live
    rate is used instead of a base_price estimate, at zero extra API cost.
    Never triggers a live SearchApi fetch itself -- a speculative paid call
    for a window the guest hasn't committed to isn't worth it; only an
    exact-dates call (check_in/check_out both set) does that (see below).
    Falls back to base_price*nights and marks the breakdown is_estimate=True
    whenever nights-only pricing can't be served from cache AND the property
    is on exact_airbnb_pricing -- a non-smart-pricing property's nights-only
    quote is base_price*nights either way (dates never change that number
    for it), so is_estimate stays False there regardless of window_start;
    only a smart-pricing property's nights-only quote is ever provisional,
    since only it would otherwise have had a real live-fetched rate."""
    exact_dates = check_in is not None and check_out is not None
    resolved_nights = (check_out - check_in).days if exact_dates else nights
    base_price = float(property_.base_price)

    live_total: float | None = None
    # A nights-only quote is only ever "estimate-grade" for a smart-pricing
    # property -- base_price*nights doesn't depend on dates at all, so a
    # non-smart-pricing property's nights-only quote is exactly as firm as
    # a dates-anchored one (both are always base_price*nights).
    is_estimate = not exact_dates and bool(property_.exact_airbnb_pricing)
    # True when exact dates were asked on a smart-pricing property but no live
    # rate could be had in time (timeout, SearchApi down, listing not
    # bookable): the figure then comes from the stale static base_price, so
    # it must not be presented -- or paid for -- as a firm live rate.
    live_rate_unavailable = False
    if property_.exact_airbnb_pricing and property_.airbnb_listing_id:
        # Airbnb Smart Pricing changes the listing's rate daily/per-date --
        # no static base_price can stay accurate for a host on it (confirmed
        # live: Property.base_price was already stale again days after being
        # manually corrected). Fetch this exact listing's current price for
        # these exact dates instead of trusting the stored number.
        if exact_dates:
            # Cache of the daily warm job first, then (on a miss) coordinates
            # + one live SearchApi price lookup -- all inside a hard time
            # budget (settings.live_pricing_budget_seconds, see
            # _live_total_within_budget). This used to be unbounded: two
            # sequential 15s HTTP calls meant a guest could wait ~30s in
            # silence for a price. Now it either answers within the budget
            # or falls back to the static base_price math below, marked as an
            # estimate, while the lookup finishes in the background and
            # warms the cache for the guest's next question.
            live_total, _ = await _live_total_within_budget(db, property_, check_in, check_out)
            live_rate_unavailable = live_total is None
        elif window_start is not None:
            # Nights-only quote, but the guest's own loose window happens to
            # start within the already-warm cache -- a cache-only probe
            # (never a live fetch, see docstring above), so this costs
            # nothing even when it misses.
            probe_check_out = window_start + timedelta(days=resolved_nights)
            try:
                live_total = await asyncio.wait_for(
                    _sum_cached_nightly_rates(property_.airbnb_listing_id, window_start, probe_check_out),
                    timeout=settings.live_pricing_budget_seconds,
                )
            except asyncio.TimeoutError:
                live_total = None

    if live_total is not None:
        is_estimate = False
        live_rate_unavailable = False
    elif live_rate_unavailable:
        is_estimate = True
    if live_total is None:
        # The host's own weekend rate (a live Airbnb rate above already carries its own per-date prices).
        live_total = _static_stay_total(property_, check_in, check_out, resolved_nights)
    discount_percent = 0.0
    if apply_discounts:
        discount_percent = await _length_of_stay_discount_percent(db, property_.id, resolved_nights, host_id=host_id)
    base_total, discount_amount, total = _stay_totals(base_price, resolved_nights, live_total, discount_percent)

    # Fees are looked up (fail-closed, defaults to 0.0 on any failure/no
    # rule) only when the guest actually asked -- tool_handlers.py never
    # sets requested_early_checkin/requested_late_checkout True unless the
    # guest explicitly requested it this call, so a host with such a rule
    # configured never has it volunteered unprompted (see GOLDEN_RULES).
    early_checkin_fee = 0.0
    if requested_early_checkin:
        early_checkin_fee = await _flat_fee(db, host_id, property_.id, "early_checkin_fee")
    late_checkout_fee = 0.0
    if requested_late_checkout:
        late_checkout_fee = await _flat_fee(db, host_id, property_.id, "late_checkout_fee")

    return PriceBreakdown(
        nights=resolved_nights,
        base_total=base_total,
        discount_percent=discount_percent,
        discount_amount=discount_amount,
        total=total,
        early_checkin_fee=early_checkin_fee,
        late_checkout_fee=late_checkout_fee,
        per_night_avg=round(total / resolved_nights, 2) if resolved_nights else base_price,
        is_estimate=is_estimate,
        live_rate_unavailable=live_rate_unavailable,
    )


@dataclass(frozen=True)
class StayPrice:
    """The applicable price of one property for the guest's stay, as used
    for recommendation budget eligibility (evaluate_stay_prices).

    per_night is the effective nightly rate (stay total / nights, after the
    automatic length-of-stay offer); total is None when the stay length is
    unknown. offer_percent/offer_min_nights describe that automatic offer
    (0/None when none applies) -- host-configured, non-negotiated, so it's
    pitched as an offer rather than held back like a negotiation discount.
    is_estimate: an Airbnb-priced property with no cached live rate for
    these nights -- base_price stands in, exactly as calculate_price's own
    nights-only path does. per_night <= 0 means no usable price on file."""

    nights: int | None
    per_night: float
    total: float | None
    standard_total: float | None
    offer_percent: float = 0.0
    offer_min_nights: int | None = None
    is_estimate: bool = False

    @property
    def has_price(self) -> bool:
        return self.per_night > 0


async def evaluate_stay_prices(
    db: AsyncSession,
    properties: list[Property],
    host_id: uuid.UUID | None,
    check_in: date | None = None,
    check_out: date | None = None,
    nights: int | None = None,
    window_start: date | None = None,
) -> dict[uuid.UUID, StayPrice]:
    """Batch applicable-stay pricing for recommendation candidates -- the
    same cases and arithmetic as calculate_price (shared via
    _best_length_of_stay_offer/_stay_totals), with two deliberate
    differences for a many-candidate, mid-call path:

    - Never a live SearchApi fetch (a paid, free-tier-limited call that can
      take seconds): exact dates use the daily-warmed nightly-rate cache,
      nights-only uses calculate_price's own window_start cache probe, and
      an Airbnb-priced property with no cached rate falls back to base_price
      marked is_estimate. get_pricing still does the live fetch for the one
      property the guest picks.
    - Automatic length-of-stay offers always apply (they're what makes a
      property fit a budget and get pitched as an offer); get_pricing/
      negotiate_rate then quote from that same offer price for a property
      whose offer was pitched (see app/voice/tools.py).

    Two DB queries total regardless of candidate count (length-of-stay
    PricingRules for all candidates, the host's approved NegotiationRules
    once) plus cached-rate lookups for Airbnb-priced candidates only."""
    if not properties:
        return {}
    exact_dates = check_in is not None and check_out is not None and check_out > check_in
    resolved_nights = (check_out - check_in).days if exact_dates else (nights if nights and nights > 0 else None)
    if resolved_nights is None:
        return {
            p.id: StayPrice(
                nights=None,
                per_night=float(p.base_price),
                total=None,
                standard_total=None,
                is_estimate=bool(p.exact_airbnb_pricing),
            )
            for p in properties
        }

    los_rules = (
        await db.scalars(
            select(PricingRule).where(
                PricingRule.property_id.in_([p.id for p in properties]),
                PricingRule.rule_type == "length_of_stay",
                PricingRule.active.is_(True),
            )
        )
    ).all()
    los_rules_by_property: dict[uuid.UUID, list[PricingRule]] = {}
    for rule in los_rules:
        los_rules_by_property.setdefault(rule.property_id, []).append(rule)
    negotiation_rules = await _approved_negotiation_rules(db, host_id)

    # Cached-rate lookups for Airbnb-priced candidates run concurrently --
    # the only per-candidate I/O left, so a large pool costs one round of
    # Redis latency rather than one per candidate.
    cache_start = check_in if exact_dates else window_start
    cache_end = check_out if exact_dates else (window_start + timedelta(days=resolved_nights) if window_start else None)

    async def _cached_total(p: Property) -> float | None:
        if not (p.exact_airbnb_pricing and p.airbnb_listing_id) or cache_start is None:
            return None
        return await _sum_cached_nightly_rates(p.airbnb_listing_id, cache_start, cache_end)

    live_totals = await asyncio.gather(*(_cached_total(p) for p in properties))

    prices: dict[uuid.UUID, StayPrice] = {}
    for p, live_total in zip(properties, live_totals):
        property_str = str(p.id)
        offer_percent, offer_min_nights = _best_length_of_stay_offer(
            los_rules_by_property.get(p.id, []),
            [r for r in negotiation_rules if property_str in (r.property_ids or [])],
            resolved_nights,
        )
        # The host's own weekend rate when "weekend rate differs" is on (never overrides a live/cached rate).
        host_total = _static_stay_total(p, check_in, check_out, resolved_nights) if live_total is None and exact_dates else None
        standard_total, _, total = _stay_totals(
            float(p.base_price), resolved_nights, live_total if live_total is not None else host_total, offer_percent
        )
        prices[p.id] = StayPrice(
            nights=resolved_nights,
            per_night=round(total / resolved_nights, 2),
            total=total,
            standard_total=standard_total,
            offer_percent=offer_percent,
            offer_min_nights=offer_min_nights,
            is_estimate=bool(p.exact_airbnb_pricing) and live_total is None,
        )
    return prices


@dataclass
class NegotiationResult:
    accepted: bool
    counter_offer: float
    asking_price: float
    message: str
    refused: bool = False
    # Phase 4D -- structured Decision fields (Phase 4C Section M/Step 9),
    # additive to the pre-existing fields above, which keep their exact
    # pre-Phase-4D meaning for every caller that doesn't read the new ones.
    # None/False are the correct values whenever no staged policy applies
    # (every call before this phase, and every flat-only host after it),
    # so nothing about existing behavior changes -- these only carry real
    # information once a host has an approved rule with `stages` set.
    is_staged: bool = False
    stage_index: int | None = None
    stage_count: int | None = None
    progressed_this_event: bool = False
    exhausted: bool = False
    # Phase 4F self-review finding: the true policy floor for THIS turn,
    # independent of counter_offer -- counter_offer is guest_offer itself
    # (unclamped) on the accepted branch below, which can be strictly
    # ABOVE floor_price whenever the guest offered more than the floor
    # required. Without this, a caller has no way to tell "exhausted AND
    # counter_offer is genuinely the max" apart from "exhausted AND the
    # guest just happened to offer/accept a number above the max" -- see
    # state_prompt_sync._negotiation_hint, which used to phrase the
    # accepted branch as "this is the maximum you're authorized to offer"
    # even when floor_price was materially lower, wrongly telling the LLM
    # to refuse further guest pushback it was actually still authorized to
    # grant. Always populated (never None) -- floor_price is computed
    # unconditionally above, on every path through this function.
    floor_price: float = 0.0
    # Vague-timeline pricing: mirrors PriceBreakdown.is_estimate -- True
    # when this negotiation ran off a nights-only base_price estimate
    # rather than a real (live or cached) dates-anchored rate. tool_handlers
    # appends a caveat to the spoken message when this is True, same as
    # handle_get_pricing does for a plain quote.
    is_estimate: bool = False
    # Mirrors PriceBreakdown.live_rate_unavailable (see there).
    live_rate_unavailable: bool = False
    # Advance and balance on counter_offer (see PriceBreakdown.advance); set by the tool handler, which has the host.
    advance: int | None = None
    balance: int | None = None


@dataclass
class HostNegotiationPolicy:
    """Resolved, ready-to-use negotiation ALLOWANCE/CEILING for one host --
    either derived from the host's own User row, or the untouched global
    defaults if it has no override. Never constructed with a status other
    than "approved" rows -- see _get_host_negotiation_policy.

    Phase 4: no longer carries guest_requests_percent/repeat_guest_percent
    -- those are resolved directly in negotiate_rate now, via
    negotiation_policy.resolve_discount_trigger against the raw approved
    rule list (that function needs rule-level data such as
    source_rule_ids, which this already-flattened dataclass has no reason
    to carry). This dataclass's remaining job is purely the two host-level
    settings (negotiation_allowed, max_discount_percent) that come from
    User itself, not from any NegotiationRule row."""

    negotiation_allowed: bool
    max_discount_percent: float


async def _get_host_negotiation_policy(db: AsyncSession, host_id: uuid.UUID | None) -> HostNegotiationPolicy:
    """Derive-on-read from the host's User row (negotiation_allowed,
    max_discount_percent_override) -- never materialized per property, so
    an edit applies everywhere immediately.

    Mandatory fallback: any failure here (no host_id, DB error) returns
    today's exact pre-existing global-constant behavior. negotiate_rate
    must never error, hang, or silently default to a 0%/100% discount
    because of this lookup -- same "don't crash, don't block" discipline as
    BRIGHT_DATA_API_KEY/SMTP_* elsewhere in this codebase, since this runs
    live, mid-call, in the guest's negotiation path.
    """
    default_policy = HostNegotiationPolicy(
        negotiation_allowed=True,
        max_discount_percent=MAX_NEGOTIATION_DISCOUNT_PERCENT,
    )
    if host_id is None:
        return default_policy

    try:
        host = await db.get(User, host_id)
    except Exception:
        logger.exception("Host negotiation policy lookup failed for host_id=%s -- using global defaults", host_id)
        return default_policy

    # host.negotiation_allowed is only ever None for an in-memory User that
    # was never flushed through the DB (server_default populates real rows)
    # -- treat that the same as "unset", i.e. allowed, not as "disabled".
    negotiation_allowed = True if host is None or host.negotiation_allowed is None else host.negotiation_allowed
    max_discount_percent = (
        float(host.max_discount_percent_override)
        if host is not None and host.max_discount_percent_override is not None
        else MAX_NEGOTIATION_DISCOUNT_PERCENT
    )

    return HostNegotiationPolicy(
        negotiation_allowed=negotiation_allowed,
        max_discount_percent=max_discount_percent,
    )


async def _is_repeat_guest_for_host(db: AsyncSession, guest_profile_id: uuid.UUID | None) -> bool | None:
    """Real Guest Memory check (memory-architecture-plan.md section 1): a repeat guest is one who has COMPLETED
    at least REPEAT_GUEST_MIN_COMPLETED_STAYS stays with THIS host -- bookings whose check-out has passed
    (guest_booking_service.completed_stays), matched on the guest's phone and scoped to the host. Phone calls
    are not stays: a guest who rang twice but never booked is not a repeat guest. Returns None (not False) when
    no signal is available at all, so the caller can fall back to the LLM-supplied guest_loyalty instead of
    assuming "new."
    """
    if guest_profile_id is None:
        return None
    try:
        guest = await db.get(GuestProfile, guest_profile_id)
        if guest is None:
            return None
        if guest.host_id is None:
            return None
        stays = await guest_booking_service.completed_stays(db, guest.host_id, guest.phone)
    except Exception:
        logger.exception("Guest memory lookup failed for guest_profile_id=%s -- falling back to guest_loyalty", guest_profile_id)
        return None
    return stays.count >= guest_booking_service.REPEAT_GUEST_MIN_COMPLETED_STAYS


async def negotiate_rate(
    db: AsyncSession,
    property_: Property,
    check_in: date | None,
    check_out: date | None,
    guest_offer: float | None,
    guest_loyalty: str = "new",
    host_id: uuid.UUID | None = None,
    guest_profile_id: uuid.UUID | None = None,
    prior_events: list["NegotiationEvent"] | None = None,
    nights: int | None = None,
    window_start: date | None = None,
    apply_discounts: bool = False,
) -> NegotiationResult:
    """prior_events (Phase 4D, generalized negotiation state -- see
    documentation design docs "Phase 4C: Negotiation Semantics Contract"):
    this call's negotiation history WITHIN THE CURRENT CALL, not including
    the guest_offer being resolved right now -- app/voice/tools.py's
    negotiate_rate wrapper passes state.negotiation_events (already
    property-scoped by ConversationState.record_negotiation_event) BEFORE
    appending this call's own event, so resolve_stage_index below only
    ever sees PRIOR events when deciding whether this NEW offer progresses
    a stage. Optional/None-default (-> stage 0, i.e. today's exact
    pre-Phase-4D behavior) so every pre-existing call site -- including
    every test in tests/test_pricing_engine.py that predates this phase --
    continues to resolve identically without passing it.

    nights/window_start (vague-timeline pricing): same exact-dates-or-nights
    shape as calculate_price itself -- negotiation runs off whatever base
    figure calculate_price resolves (a real cached live rate if window_start
    happens to land in the smart-pricing cache, else base_price*nights),
    same as get_pricing. Per user decision: negotiation is never blocked
    just because dates aren't final yet -- the host's own discount policy
    still applies to the estimate."""
    # apply_discounts: True only when this property's automatic length-of-
    # stay offer was already pitched to the guest (app/voice/tools.py).
    # Product decision: that offer is the discount for this stay, given once
    # in the first pitch -- negotiation never stacks a second discount on
    # top of it (and never quotes above it either), see below.
    breakdown = await calculate_price(
        db,
        property_,
        check_in,
        check_out,
        apply_discounts=apply_discounts,
        host_id=host_id if apply_discounts else None,
        nights=nights,
        window_start=window_start,
    )
    asking_price = breakdown.total

    if apply_discounts and breakdown.discount_percent > 0:
        accepted = guest_offer is not None and guest_offer >= asking_price
        return NegotiationResult(
            accepted=accepted,
            counter_offer=guest_offer if accepted else asking_price,
            asking_price=asking_price,
            floor_price=asking_price,
            refused=not accepted,
            is_estimate=breakdown.is_estimate,
            live_rate_unavailable=breakdown.live_rate_unavailable,
            message=(
                f"Great -- ₹{guest_offer:,.0f} total for {breakdown.nights} nights at {property_.name} works."
                if accepted
                else f"₹{asking_price:,.0f} for {breakdown.nights} nights already includes the "
                f"{breakdown.discount_percent:.0f}% longer-stay offer on {property_.name} -- that's the best price "
                "I can do. Happy to connect you with the host if you'd like to discuss it further."
            ),
        )

    policy = await _get_host_negotiation_policy(db, host_id)

    if not policy.negotiation_allowed:
        return NegotiationResult(
            accepted=False,
            counter_offer=asking_price,
            asking_price=asking_price,
            floor_price=asking_price,
            refused=True,
            is_estimate=breakdown.is_estimate,
            live_rate_unavailable=breakdown.live_rate_unavailable,
            message=(
                f"I checked, but ₹{asking_price:,.0f} for {breakdown.nights} nights is already our best price "
                f"on {property_.name} -- I'm not able to offer a further discount. Happy to connect you with "
                f"the host if you'd like to discuss it further."
            ),
        )

    # trigger_type="repeat_guest_same_host": prefer the real Guest Memory
    # signal (completed stays, host-scoped) when a guest profile is
    # resolvable; fall back to the LLM-supplied guest_loyalty argument
    # ("returning"/"frequent") only when it isn't -- e.g. a caller_number
    # that never resolved to a profile. Never silently treat "no signal" as
    # "not a repeat guest" if the LLM itself said otherwise.
    guest_memory_signal = await _is_repeat_guest_for_host(db, guest_profile_id)
    if guest_memory_signal is not None:
        is_repeat_guest = guest_memory_signal
    else:
        is_repeat_guest = guest_loyalty in ("returning", "frequent")

    negotiation_rules = await _approved_negotiation_rules(db, host_id)
    property_rules = await _approved_property_pricing_rules(db, host_id, property_.id)

    # Phase 4D: the stage THIS TURN'S offer should be evaluated/authorized
    # against is derived from prior events PLUS this call's own guest_offer
    # -- resolve_stage_index's own progression rule (Phase 4C Section D)
    # already guarantees a first numeric offer lands on stage 0 regardless
    # of its size (there is no "highest_seen" yet to compare against), and
    # that a repeated/lower/None offer never advances past whatever prior
    # events already reached -- so including the current event in the
    # derivation is what makes THIS turn's resolved discount reflect
    # whether THIS offer just progressed, not the turn before it. The
    # stage COUNT that bounds this derivation must come from whichever
    # rule would actually be resolved -- but which rule resolves can
    # itself depend on is_repeat_guest, which doesn't depend on
    # stage_index at all, so there's no circularity: compute the candidate
    # stage counts up front from the raw approved rules (cheap, pure,
    # already-fetched data), independent of stage_index itself.
    candidate_stage_counts = [
        len(rule.stages) for rule in negotiation_rules + property_rules if rule.stages
    ]
    stage_count_for_derivation = max(candidate_stage_counts) if candidate_stage_counts else 0
    events = prior_events or []
    stage_index_before = negotiation_policy.resolve_stage_index(events, stage_count_for_derivation)
    if guest_offer is not None:
        # Deferred import -- see the identical note further below on why
        # this stays a cheap, non-circular import rather than a
        # module-level dependency on app/voice/*.
        from app.voice.conversation_state import NegotiationEvent

        current_event = NegotiationEvent(guest_offer=guest_offer, property_id=str(property_.id))
        stage_index = negotiation_policy.resolve_stage_index(events + [current_event], stage_count_for_derivation)
    else:
        # guest_offer=None never progresses (Phase 4C Section E/S.1.6) --
        # resolves against whatever stage prior events already reached.
        stage_index = stage_index_before

    # Phase 4: the repeat-guest-vs-guest-requests precedence itself is now
    # the SAME live function negotiation_policy.py's own tests exercise
    # (resolve_discount_trigger) -- previously this if/elif chain and that
    # function were two separate implementations of one precedence rule,
    # only the chain here was actually wired in. Fetches the raw approved
    # rules directly via _approved_negotiation_rules (the same helper
    # _approved_property_pricing_rules below also calls, just for a
    # different, property-filtered purpose) since resolve_discount_trigger
    # needs rule-level data (source_rule_ids), not the already-flattened
    # HostNegotiationPolicy floats _get_host_negotiation_policy returns.
    trigger_decision = negotiation_policy.resolve_discount_trigger(
        negotiation_rules,
        negotiation_policy.GuestNegotiationContext(is_repeat_guest=is_repeat_guest),
        stage_index=stage_index,
    )
    if trigger_decision is not None:
        discount_percent = trigger_decision.percent
        discount_percent_source = trigger_decision
    else:
        # No approved rule applies to this guest: NO discount. There is no
        # flat default -- a discount is only ever one the host approved (a
        # NegotiationRule above, or a property pricing rule below). A
        # loyalty bonus is never added either: returning guests get a loyalty
        # discount if and only if the host's policy has a discount_repeat_guest
        # rule (resolved above), never from the LLM's guest_loyalty alone.
        discount_percent = 0.0
        discount_percent_source = None

    # A rule_type="custom" NegotiationRule is a host-authored, per-property
    # freeform concession (e.g. "for this villa specifically, I can go to
    # 20% for a returning guest") -- takes priority over the chain above ONLY
    # if it's MORE generous, never less; a property-specific concession the
    # host explicitly approved should never leave the guest worse off than
    # the host-wide discount_* policy would already give them. Also
    # raises the CEILING (policy.max_discount_percent) itself, not just the
    # resolved discount_percent -- self-review fix: without this, an
    # approved 20% custom rule was silently re-clamped back down to the
    # default 15% ceiling two lines below, making the concession a no-op
    # for any value above MAX_NEGOTIATION_DISCOUNT_PERCENT/the host's own
    # override, exactly the case this rule type exists for.
    custom_ceiling = policy.max_discount_percent
    custom = negotiation_policy.resolve_custom_property_ceiling(property_rules, stage_index=stage_index)
    if custom is not None:
        # Phase 4D correctness fix (caught in self-review, not by the
        # original test suite): track which decision object actually
        # produced the winning discount_percent AT THE MOMENT this max()
        # is evaluated, not by re-comparing floats against the final
        # max_discount_percent afterward. Re-deriving "who won" from a
        # later float comparison breaks the moment custom.percent
        # coincidentally ties max_discount_percent for a reason OTHER than
        # actually being the winning candidate (e.g. custom_ceiling's own
        # max() below happens to land on the same number) -- confirmed via
        # a direct probe: a staged trigger_decision at 12% plus a flat
        # custom rule ALSO at 12% silently reported is_staged=False,
        # because custom.percent(12) == max_discount_percent(12) even
        # though custom never actually raised discount_percent above
        # trigger_decision's own 12%. This branch is evaluated inline with
        # the max() itself, so it can never disagree with which operand
        # actually won.
        if custom.percent > discount_percent:
            discount_percent_source = custom
        discount_percent = max(discount_percent, custom.percent)
        custom_ceiling = max(custom_ceiling, custom.percent)

    max_discount_percent = min(custom_ceiling, discount_percent)

    if max_discount_percent <= 0:
        # Money rule: nothing the host has approved authorizes a discount for
        # this guest, so the only number that may be spoken is the standard
        # price on file -- whether the guest named a number or not. Nobody is
        # ever charged more than it, so a higher offer is accepted at it.
        accepted = guest_offer is not None and guest_offer >= asking_price
        return NegotiationResult(
            accepted=accepted,
            counter_offer=asking_price,
            asking_price=asking_price,
            floor_price=asking_price,
            refused=not accepted,
            is_estimate=breakdown.is_estimate,
            live_rate_unavailable=breakdown.live_rate_unavailable,
            message=(
                f"Great -- ₹{asking_price:,.0f} total for {breakdown.nights} nights at {property_.name} works."
                if accepted
                else f"I only have ₹{asking_price:,.0f} on file for {breakdown.nights} nights at "
                f"{property_.name}. Would you like me to connect you with the host?"
            ),
        )

    floor_price = round(asking_price * (1 - max_discount_percent / 100), 2)

    # Phase 4D Decision-contract fields: winning_decision is whichever
    # ResolvedDiscount actually produced discount_percent BEFORE the
    # ceiling clamp (tracked above, inline, never re-derived from a float
    # comparison after the fact). If the ceiling clamp (min() with
    # custom_ceiling) is what reduced the final number, that's a separate
    # concern from WHICH rule authorized the underlying percent -- this
    # field answers "which policy is the guest negotiating under," not
    # "which number happened to match the final price."
    winning_decision = discount_percent_source
    is_staged = winning_decision.is_staged if winning_decision is not None else False
    stage_count = winning_decision.stage_count if winning_decision is not None else None
    # progressed_this_event: did resolving THIS guest_offer move the stage
    # index forward from where prior events alone had already reached?
    # guest_offer=None can never progress (Phase 4C Section E/S.1.6) --
    # already guaranteed above, since stage_index falls back to
    # stage_index_before whenever guest_offer is None, making this
    # comparison False by construction in that case, not a separate check.
    progressed_this_event = is_staged and stage_index > stage_index_before
    exhausted = is_staged and stage_count is not None and stage_index >= stage_count - 1

    if guest_offer is None:
        # Guest asked us to name a price rather than stating their own offer --
        # propose our best price directly instead of comparing against a number.
        return NegotiationResult(
            accepted=True,
            counter_offer=floor_price,
            asking_price=asking_price,
            floor_price=floor_price,
            is_staged=is_staged,
            stage_index=stage_index if is_staged else None,
            stage_count=stage_count,
            progressed_this_event=False,
            exhausted=exhausted,
            is_estimate=breakdown.is_estimate,
            live_rate_unavailable=breakdown.live_rate_unavailable,
            message=(
                f"Good news -- for {property_.name}, I can bring it down to ₹{floor_price / breakdown.nights:,.0f} "
                f"per night, ₹{floor_price:,.0f} total over {breakdown.nights} nights "
                f"(our standard rate is ₹{asking_price:,.0f})."
            ),
        )

    if guest_offer >= floor_price:
        return NegotiationResult(
            accepted=True,
            counter_offer=guest_offer,
            asking_price=asking_price,
            floor_price=floor_price,
            is_staged=is_staged,
            stage_index=stage_index if is_staged else None,
            stage_count=stage_count,
            progressed_this_event=progressed_this_event,
            exhausted=exhausted,
            is_estimate=breakdown.is_estimate,
            live_rate_unavailable=breakdown.live_rate_unavailable,
            message=(
                f"Good news -- I was able to accept ₹{guest_offer / breakdown.nights:,.0f} per night for "
                f"{property_.name}, ₹{guest_offer:,.0f} total over {breakdown.nights} nights."
            ),
        )

    return NegotiationResult(
        accepted=False,
        counter_offer=floor_price,
        asking_price=asking_price,
        floor_price=floor_price,
        is_staged=is_staged,
        stage_index=stage_index if is_staged else None,
        stage_count=stage_count,
        progressed_this_event=progressed_this_event,
        exhausted=exhausted,
        is_estimate=breakdown.is_estimate,
        live_rate_unavailable=breakdown.live_rate_unavailable,
        message=(
            f"I checked, but ₹{guest_offer:,.0f} is a bit below what I can do on {property_.name}. "
            f"The best I can offer is ₹{floor_price / breakdown.nights:,.0f} per night, "
            f"₹{floor_price:,.0f} total for {breakdown.nights} nights "
            f"(our standard rate is ₹{asking_price:,.0f})."
        ),
    )
