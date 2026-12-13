"""Renders a RecommendationResult (structured PropertyCards) into the
natural-language string actually spoken to a guest.

Kept as a SEPARATE step from handle_recommend_properties's SQL/filtering
logic on purpose: property_recommendation_guard.py used to regex-parse this
rendered text back into structured data to do its job (strip leaked
property_id asides, verify the model actually named a recommended
property). That coupling silently broke if the string format ever changed
without the regex being updated in lockstep. Now the guard is handed the
same RecommendationResult/PropertyCard objects directly -- this module's
output is ONLY for speech, never re-parsed by anything downstream.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

from app.services.property.budget import BudgetConstraint
from app.services.property.card import PropertyCard
from app.services.property.price_band import PriceBand
from app.services.property.price_tiers import (
    OVERVIEW_NAMES_PER_TIER,
    PresentationMode,
    PriceTier,
    build_price_tiers,
    presentation_mode,
    same_price_groups,
    spoken_range,
)

_NUMBER_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six"}

# Phase 2.6 (documentation/agent-conversation-improvement.md): grounded in
# real, already-computed signals (result count, whether the combo/fallback
# path fired) -- deliberately NOT an LLM self-reported number, which would
# just be another hallucination-shaped output. "strong" = exactly one clean
# match; "moderate" = 2-3 comparable options to choose between; "weak" = the
# combo/fallback path fired (no single property was a full match).
RecommendationConfidence = Literal["strong", "moderate", "weak"]


@dataclass(frozen=True)
class PartiallyAvailableProperty:
    """Availability-first recommendations, Implementation 3: a property that
    is NOT eligible for the main recommended list (a real, guest-visible
    conflict exists somewhere in the requested window -- see
    calendar_service.AvailabilityWindowResult's own docstring for the
    "partial" status definition this represents) but is retained here,
    separately from PropertyCard.options, so the agent has the structured
    data needed to name the actual conflicting dates rather than silently
    dropping the property with no explanation -- matching the task's own
    example phrasing: "There is a booking on this property from October 3rd
    to 5th... once your dates are finalised I can check again." Deliberately
    a SEPARATE, much smaller structure than PropertyCard (not another
    PropertyCard field) -- a partially-available property is never a clean
    recommendation, so it should be structurally impossible to render it
    through format_property_pitch_line's normal per-option path."""

    spoken_name: str
    conflicting_bookings: list[tuple[date, date]] = field(default_factory=list)


@dataclass
class RecommendationResult:
    options: list[PropertyCard]
    combo_note: str = ""
    not_found: bool = False
    recommendation_confidence: RecommendationConfidence = "moderate"
    # Availability-first recommendations, Implementation 3: see
    # PartiallyAvailableProperty's own docstring. Empty on every existing
    # caller/test that doesn't pass check_in/check_out through to
    # orchestrator.recommend_properties -- purely additive, never populated
    # unless a real availability check actually ran and found a partial
    # conflict.
    partially_available: list[PartiallyAvailableProperty] = field(default_factory=list)
    # Explicit budget semantics (app/services/property/budget.py): the
    # normalized budget this search actually applied (None = no budget), and
    # properties within NEAR_BUDGET_STRETCH of it but NOT within it -- kept
    # out of `options` so the guard/state never treat them as matches.
    budget: BudgetConstraint | None = None
    near_budget: list[PropertyCard] = field(default_factory=list)
    # One better-but-pricier property (premium, or more of what the guest
    # asked for) pitched after the options as "a bit steeper" -- see
    # orchestrator._pick_upsell. Like near_budget, never part of `options`.
    upsell: PropertyCard | None = None
    upsell_reason: str = ""
    # True only when the search itself errored (never for zero matches) --
    # see recommendation_failed_result. An empty search and a backend failure
    # must never render the same, or a crash becomes "nothing fits your
    # budget" (confirmed live 2026-09-25).
    failed: bool = False
    # True when properties fit the group but every one was ruled out because
    # the host's policy does not allow the party/event the guest described.
    gathering_blocked: bool = False
    # Set when nothing matched the area the guest named (see
    # orchestrator._describe_missing_location): the area, and the cities (with
    # property counts) the host DOES have properties in, so the reply offers real
    # alternatives instead of handing the guest to the host over a place we don't cover.
    missing_location: str = ""
    available_areas: list[str] = field(default_factory=list)
    # The host's own spelling of the area the guest named ("Indiranagar" for "Indira Nagar"), set only
    # when the search resolved it to one of the host's localities (location_match). It is what the
    # preferred_location slot stores, so the area lock compares like with like.
    resolved_location: str = ""
    # The guest's words matched none of the host's places, but sound like one or two of them ("Bangle" for
    # Bengaluru). The reply ASKS which they meant -- it never says "we have nothing in <what was heard>"
    # and never names a place the host does not have. outcome is "confident" (one place) or "ambiguous".
    # The tight price band the spoken options sit in (price_band.choose_in_band), or None when no band applied.
    price_band: PriceBand | None = None
    # How much dearer the teaser (`upsell`, when no budget was stated) is than the dearest spoken option.
    teaser_delta: float = 0.0
    party_size: int | None = None
    suggested_places: list[str] = field(default_factory=list)
    suggestion_outcome: str = ""
    missing_location_heard: str = ""
    # True when the search hit sql_search.MAX_CANDIDATES: the options are the lowest-priced of a larger set, so the
    # reply must not claim to have named the whole portfolio.
    candidates_truncated: bool = False
    # What the ONE narrowing question may be about when there are too many options to read out (budget /
    # bedrooms / amenities the guest has not already given). Set by the orchestrator.
    narrow_by: list[str] = field(default_factory=list)

    def ordered_options(self) -> list[PropertyCard]:
        """The options in spoken order: price, lowest first (ties keep the order they arrived in)."""
        return sorted(self.options, key=lambda card: card.nightly_rate)

    @property
    def presentation(self) -> PresentationMode:
        """How these options are spoken: "list" (plainly), "tiers" (grouped, every name) or "overview"."""
        return presentation_mode(len(self.options))

    @property
    def tiers(self) -> list[PriceTier]:
        """The price tiers, lowest first, computed here in code (price_tiers.build_price_tiers) so the model reads
        them out and never invents a bucket. Each tier carries its price range, its property count and every
        property_id in ascending price order."""
        return build_price_tiers([(card.property_id, card.nightly_rate) for card in self.options])

    def names_expected_aloud(self) -> set[uuid.UUID]:
        """property_ids of the options the reply is expected to NAME. Every option for a plain list or a tier
        list; in a tier overview only the first OVERVIEW_NAMES_PER_TIER (the lowest-priced) of each tier."""
        if self.presentation != "overview":
            return {card.property_id for card in self.options}
        return {key for tier in self.tiers for key in tier.keys[:OVERVIEW_NAMES_PER_TIER]}


def recommendation_failed_result() -> RecommendationResult:
    return RecommendationResult(options=[], failed=True)


# Success vs failure itself is carried by app/voice/tool_contract.py's
# result envelope ("success"/"status"); this text is the failure message.
RECOMMENDATION_FAILED_TEXT = (
    "The property search did not run (a system error, NOT an empty result). You have no property options "
    "from this call: do not name, describe, or price any property, and do not say nothing matched. Tell the "
    "guest you couldn't pull up the options just now and offer to have the host get back to them."
)

_NOT_FOUND_TEXT = "I couldn't find a property in our portfolio matching that -- let me connect you with the host directly."

# Public (not _-prefixed) -- app/voice/response_shape_guard.py (Phase 4.3,
# documentation/agent-conversation-improvement.md) also imports this
# directly, to recognize a recommendation block's fixed intro text when
# checking whether a response contains more than one.
CONFIDENCE_INTROS: dict[RecommendationConfidence, str] = {
    "strong": "This one's a great fit:",
    "moderate": "I have a couple of options that could work well:",
    "weak": "I don't have a single perfect match, but here's what could work if we combine two units:",
}


def confidence_for_result(options: list[PropertyCard], combo_note: str) -> RecommendationConfidence:
    """Deterministic mapping from signals the orchestrator already computes
    -- never a new judgment call handed to the model. combo_note firing
    already means no single property was a full match (sql_search's own
    fallback path), a real lower-confidence signal, not a guess."""
    if combo_note:
        return "weak"
    if len(options) == 1:
        return "strong"
    return "moderate"


def _number_word(n: int) -> str:
    return _NUMBER_WORDS.get(n, str(n))


def _join_natural(items: list[str]) -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return " and ".join(items)


def _stay_price_clause(card: PropertyCard) -> str:
    """The guest's actual stay total, pre-computed (the model never
    multiplies), plus the host's automatic length-of-stay offer when one
    applies -- stated as a concrete offer so it can be pitched with
    conviction. Empty when the stay length isn't known."""
    sp = card.stay_price
    if sp is None or sp.total is None or not sp.nights:
        return ""
    nights = f"{sp.nights} night{'s' if sp.nights != 1 else ''}"
    if sp.offer_percent:
        clause = (
            f" -- with the host's {sp.offer_min_nights}+ night offer ({sp.offer_percent:.0f}% off) your {nights} "
            f"come to ₹{sp.total:,.0f} instead of ₹{sp.standard_total:,.0f}"
        )
    elif sp.nights > 1:
        clause = f" (₹{sp.total:,.0f} for your {nights})"
    else:
        clause = ""
    if sp.is_estimate:
        clause += " -- an estimate until the exact dates are priced"
    return clause


def format_property_pitch_line(card: PropertyCard, index: int) -> str:
    return f"{index}. {_pitch_body(card)}"


def _pitch_body(card: PropertyCard, with_comparison: bool = True) -> str:
    """One property's facts as the tool result carries them (the spoken name first, property_id last)."""
    descriptor_parts = []
    if card.bedroom_count:
        descriptor_parts.append(f"{_number_word(card.bedroom_count)}-bedroom")
    if card.property_type:
        descriptor_parts.append(card.property_type)
    descriptor = " ".join(descriptor_parts) or "property"

    amenity_phrase = f" with {_join_natural(card.top_amenities)}" if card.top_amenities else ""

    # Phase 2.2 (documentation/agent-conversation-improvement.md): ties the
    # recommendation back to why it matches THIS guest, not just what the
    # property is -- e.g. "sleeps 6 -- good for a group of friends who want
    # a private pool." One added clause, not a second sentence (requirement
    # #5's "no information dumping" applies to a good reason just as much as
    # a bad one); card.match_reasons is already capped at 2 by
    # match_reasons_for_card, and empty (producing no clause at all) when no
    # guest criteria were given, per that function's own no-fabrication rule.
    #
    # comparison_note (Recommendation engine v2 -- "why not that one"/tradeoff
    # reasoning) joins into the SAME clause rather than adding a second one --
    # the existing voice-friendly discipline above applies just as much to a
    # comparison as to a match reason. card.comparison_note (set by card.py's
    # comparison_notes function) already caps this to one short fact
    # ("₹1,000 more than Palm Retreat a night"), so joining it alongside
    # match_reasons never produces more than the two-reasons-plus-one-
    # comparison ceiling those two functions already independently enforce.
    clause_parts = list(card.match_reasons)
    if card.comparison_note and with_comparison:
        clause_parts.append(card.comparison_note)
    # amenity_checklist (Recommendation conversations, "Phase X"): required_
    # amenities is a soft ranking preference now, not a hard filter, so a
    # returned property can genuinely have some but not all of a guest's
    # accumulated amenity requests. Per explicit product direction, this
    # must be spoken explicitly (which it has, which it doesn't) so the
    # guest can decide -- joins the same clause, same voice-friendly
    # discipline as match_reasons/comparison_note above, never a second
    # sentence. card.py's amenity_checklist_note already only produces this
    # for a genuinely partial match (2+ requested amenities, neither
    # all-matched nor all-missing), so it's never redundant with the
    # existing single-amenity "has the X you asked for" match_reasons clause.
    if card.amenity_checklist:
        clause_parts.append(card.amenity_checklist)
    reason_clause = f" -- {_join_natural(clause_parts)}" if clause_parts else ""

    return (
        f"{card.spoken_name}, a {descriptor}{amenity_phrase} in {card.city or 'unlisted city'} "
        f"for ₹{card.nightly_rate:,.0f} a night{_stay_price_clause(card)}, sleeps {card.max_guests}{reason_clause}. "
        f"{card.stay_options_note + ' ' if card.stay_options_note else ''}"
        f"{card.policy_note + ' ' if card.policy_note else ''}"
        f"(property_id: {card.property_id})"
    )


def _format_partial_availability_line(entry: PartiallyAvailableProperty) -> str:
    # Availability-first recommendations, Implementation 3: names the actual
    # conflicting dates, matching the task's own example phrasing precisely
    # ("There is a booking on this property from October 3rd to 5th"). Never
    # a generic "not available" -- the whole point of this structure existing
    # separately from a hard exclusion is that the guest gets the real,
    # specific reason instead of the property just silently disappearing.
    conflicts = ", ".join(
        f"{check_in.isoformat()} to {check_out.isoformat()}" for check_in, check_out in entry.conflicting_bookings
    )
    return (
        f"{entry.spoken_name} has a booking from {conflicts} that overlaps part of the requested dates. "
        f"Once the guest's exact dates are finalized, check again -- it may still work, or another "
        f"property can be recommended instead."
    )


def _rupees(amount: float) -> str:
    return f"₹{amount:,.0f}"


def _amount_phrase(budget: BudgetConstraint) -> str:
    """The figure(s) as the guest said them: "₹7,000", "₹10,000 to ₹15,000",
    "around ₹4,000"."""
    if budget.is_range:
        return f"{_rupees(budget.min_amount)} to {_rupees(budget.amount)}"
    if budget.approximate:
        return f"around {_rupees(budget.amount)}"
    return _rupees(budget.amount)


def _budget_phrase(budget: BudgetConstraint) -> str:
    """The applied budget in the guest's own basis, with the other basis
    pre-computed alongside it -- the model relays these numbers, it never
    derives one from the other itself."""
    if budget.basis == "total_stay":
        nightly = _rupees(budget.max_nightly_rate)
        if budget.min_nightly_rate is not None:
            nightly = f"{_rupees(budget.min_nightly_rate)} to {nightly}"
        phrase = f"{_amount_phrase(budget)} total for {budget.nights} nights (about {nightly} a night)"
    else:
        phrase = f"{_amount_phrase(budget)} per night"
        if budget.max_total_rate is not None and budget.nights and budget.nights > 1:
            if budget.floor is not None:
                total = f"{_rupees(budget.floor * budget.nights)} to {_rupees(budget.max_total_rate)}"
            else:
                total = _rupees(budget.max_total_rate)
            phrase += f" ({total} for {budget.nights} nights)"
        if budget.basis_assumed:
            phrase += " -- assumed per night since the guest didn't say; don't ask about it again"
    if budget.approximate:
        # "Around" is a band, not a ceiling: say what was actually applied so
        # the agent never describes a ₹4,500 pick as "over their 4k".
        phrase += (
            f" -- 'around' was applied as roughly {_rupees(budget.floor)} to {_rupees(budget.ceiling)} "
            f"({_rupees(budget.amount)} is the centre, not a hard ceiling)"
        )
    return phrase


def _clarification_text(budget: BudgetConstraint) -> str:
    amount = _amount_phrase(budget)
    if budget.clarification == "budget_basis":
        question = f"is that {amount} per night, or {amount} for the entire stay?"
    elif budget.clarification == "stay_length" and budget.basis == "total_stay":
        question = f"how many nights is the {amount} total budget for?"
    elif budget.clarification == "stay_length":
        question = "how many nights they're planning to stay?"
    else:
        question = "what their budget is in rupees?"
    return (
        f"Not searched yet -- one detail is needed first. Ask the guest one short question: {question} "
        "Then call recommend_properties again with their answer. Do not name or suggest any property until then."
    )


def _format_near_budget_line(card: PropertyCard, budget: BudgetConstraint) -> str:
    sp = card.stay_price
    total = sp.total if sp is not None else None
    below = budget.position(card.applicable_nightly_rate, total) == "below"
    gap = _rupees(
        budget.under_budget_by(card.applicable_nightly_rate, total)
        if below
        else budget.over_budget_by(card.applicable_nightly_rate, total)
    )
    direction = "under" if below else "over"
    if budget.basis == "total_stay" and total is not None:
        price = f"{_rupees(total)} for {sp.nights} nights, {gap} {direction} their total budget"
    else:
        price = f"{_rupees(card.applicable_nightly_rate)} a night, {gap} a night {direction} their budget"
    if below:
        label = (
            "Slightly BELOW the guest's budget range (cheaper than the range they asked for -- only mention as an "
            "alternative, never as inside their range)"
        )
    else:
        label = "Slightly ABOVE the guest's budget (only mention as a stretch option, never as within budget)"
    return (
        f"{label}: "
        f"{card.spoken_name} in {card.city or 'unlisted city'} at {price}, sleeps {card.max_guests}. "
        f"(property_id: {card.property_id})"
    )


def _format_upsell_line(card: PropertyCard, reason: str, budget: BudgetConstraint) -> str:
    """Per product direction (Mira as a sales agent): the better option is
    pitched in the SAME turn as the in-budget ones, with its real price and
    the host's offer stated up front -- the offer is the one discount for
    it, never held back for a later negotiation."""
    sp = card.stay_price
    total = sp.total if sp is not None else None
    over = _rupees(budget.over_budget_by(card.applicable_nightly_rate, total))
    over_phrase = f"{over} over their total budget" if budget.basis == "total_stay" and total is not None else (
        f"{over} a night over their budget"
    )
    offer = (
        " Lead with the offer -- it's already the best price on it."
        if sp is not None and sp.offer_percent
        else ""
    )
    return (
        "STEEPER OPTION (above budget -- after the options above and before your one closing question, tell the "
        "guest you have another option that's a bit steeper, give its price, and say why it's worth it; never "
        "present it as within budget):"
        f"{offer}\n{card.spoken_name} in {card.city or 'unlisted city'} -- {reason} -- for "
        f"₹{card.nightly_rate:,.0f} a night{_stay_price_clause(card)}, sleeps {card.max_guests}; {over_phrase}. "
        f"(property_id: {card.property_id})"
    )


def _format_teaser_line(card: PropertyCard, reason: str, delta: float) -> str:
    """The one-tier-up teaser for a guest who named a price level or a figure with no budget ceiling to
    compare against: its real price, how much more than the options above, and the one real reason."""
    more = f", about {_rupees(delta)} a night more than the options above" if delta > 0 else ""
    return (
        "STEEPER OPTION (one tier up -- after the options above and before your one closing question, say in ONE "
        "short sentence that if they can stretch a little you have another; give its price and why it is worth it; "
        "never present it as within their range):\n"
        f"{card.spoken_name} in {card.city or 'unlisted city'} -- {reason} -- for ₹{card.nightly_rate:,.0f} a "
        f"night{_stay_price_clause(card)}, sleeps {card.max_guests}{more}. (property_id: {card.property_id})"
    )


def _offer_line(result: RecommendationResult) -> str:
    """Host-configured automatic length-of-stay offers on the recommended
    options are a real selling point -- per product direction, pitch them
    with conviction rather than holding them back like a negotiation
    discount (get_pricing/negotiate_rate then quote from the offer price for
    these properties, so the guest never hears a higher number later)."""
    names = [c.spoken_name for c in result.options if c.stay_price is not None and c.stay_price.offer_percent]
    if not names:
        return ""
    fits = " and that it brings the stay within their budget" if result.budget is not None else ""
    return (
        f"\nOFFER: {', '.join(names)} {'has' if len(names) == 1 else 'have'} an automatic longer-stay offer for "
        f"this stay. Pitch it confidently as a real offer{fits}, and end with one question (e.g. would they like "
        "the details)."
    )


def _names_phrase(cards: list[PropertyCard]) -> str:
    names = [card.spoken_name for card in cards]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _what_sets_apart(group: list[PropertyCard]) -> str:
    """For options at the same price: the one real difference each has, from the card's own facts (an amenity
    not every member lists, a different bedroom count or capacity). Empty-handed is said plainly, so the model
    never invents a difference to fill the sentence."""
    parts = []
    for card in group:
        others = [o for o in group if o is not card]
        facts = [a for a in card.top_amenities if any(a not in o.top_amenities for o in others)][:2]
        if card.bedroom_count and any(o.bedroom_count != card.bedroom_count for o in others):
            facts.append(f"{_number_word(card.bedroom_count)} bedrooms")
        if any(o.max_guests != card.max_guests for o in others):
            facts.append(f"sleeps {card.max_guests}")
        if facts:
            parts.append(f"{card.spoken_name}: {', '.join(facts)}")
    if not parts:
        return "nothing on file sets them apart -- say they are the same price and do not invent a difference"
    return "; ".join(parts)


def _compact_line(card: PropertyCard) -> str:
    """A property that is not read out in a tier overview: enough to answer a follow-up and to act on it (the
    property_id is how send_photos / get_pricing / check_calendar name it)."""
    bedrooms = f"{_number_word(card.bedroom_count)}-bedroom " if card.bedroom_count else ""
    return (
        f"- {card.spoken_name}, {bedrooms}{card.property_type or 'property'} in {card.city or 'unlisted city'}, "
        f"₹{card.nightly_rate:,.0f} a night, sleeps {card.max_guests} (property_id: {card.property_id})"
    )


def _tier_heading(tier: PriceTier, tier_count: int) -> str:
    noun = "property" if tier.count == 1 else "properties"
    exact = (
        f"₹{tier.low:,.0f}" if round(tier.low) == round(tier.high) else f"₹{tier.low:,.0f} to ₹{tier.high:,.0f}"
    )
    return (
        f"TIER {tier.position} of {tier_count} ({tier.label}): {tier.count} {noun}, {spoken_range(tier.low, tier.high)} "
        f"a night (exact {exact})"
    )


def _truncation_note(result: RecommendationResult) -> str:
    if not result.candidates_truncated:
        return ""
    return (
        f"\nNOTE: more properties fit than could be pulled in -- these {len(result.options)} are the lowest-priced. "
        "Do not say this is every property the host has."
    )


def _render_list(result: RecommendationResult, options: list[PropertyCard]) -> str:
    """Up to PLAIN_LIST_MAX_OPTIONS: plain, lowest price first, options at the same price merged into one group."""
    intro = CONFIDENCE_INTROS[result.recommendation_confidence]
    by_id = {card.property_id: card for card in options}
    lines = ["(Lowest price first. Vary your sentence structure -- never one same-shaped sentence per option.)"]
    for group_ids in same_price_groups([(card.property_id, card.nightly_rate) for card in options]):
        group = [by_id[key] for key in group_ids]
        if len(group) > 1:
            lines.append(
                f"SAME PRICE, ₹{group[0].nightly_rate:,.0f} a night: say {_names_phrase(group)} in ONE sentence, "
                f"not one sentence each. What sets them apart -- {_what_sets_apart(group)}."
            )
        lines.extend(f"- {_pitch_body(card)}" for card in group)
    return intro + "\n" + "\n".join(lines)


def _render_tiers(result: RecommendationResult, options: list[PropertyCard]) -> str:
    """PLAIN_LIST_MAX_OPTIONS+1 up to TIER_LIST_MAX_OPTIONS: grouped into price tiers computed here, EVERY
    property named."""
    by_id = {card.property_id: card for card in options}
    tiers = result.tiers
    parts = [
        f"I have {len(options)} options that fit, in {len(tiers)} price tier{'s' if len(tiers) != 1 else ''} "
        "listed from the lowest price up. Say them tier by tier in this order: each tier's price range, then EVERY "
        "property in it by name -- none left out. Use these ranges only; never make up another grouping or price. "
        "Do not read out each property's own price or detail unless the guest asks. Then offer to describe any "
        "of them, or to narrow by budget, guests or amenities -- ONE question." + _truncation_note(result)
    ]
    for tier in tiers:
        parts.append(_tier_heading(tier, len(tiers)) + ":")
        parts.extend(f"- {_pitch_body(by_id[key], with_comparison=False)}" for key in tier.keys)
    return "\n".join(parts)


def _render_overview(result: RecommendationResult, options: list[PropertyCard]) -> str:
    """More than TIER_LIST_MAX_OPTIONS: a tier overview only -- each tier's range, how many it holds and its first
    few names -- then ONE narrowing question. Every property is still in the result (with its property_id) so a
    follow-up about one that was not named can be answered and acted on."""
    by_id = {card.property_id: card for card in options}
    tiers = result.tiers
    dimensions = result.narrow_by or ["budget", "bedrooms", "amenities"]
    parts = [
        f"I have {len(options)} options that fit -- too many to read out one by one. Give a TIER OVERVIEW only: "
        "for each tier below say its price range and how many properties it holds, and name ONLY the properties "
        f"under NAME ALOUD (the {OVERVIEW_NAMES_PER_TIER} lowest-priced in that tier at most). Do not read out any "
        "other property. Use these ranges and counts only; never make up another grouping. Then ask exactly ONE "
        f"narrowing question, about {' or '.join(dimensions)} (whichever the guest has not already given), and name "
        "no more properties until they answer. When they answer, pick from the properties listed here -- or "
        "search again if it is a budget or an amenity." + _truncation_note(result)
    ]
    for tier in tiers:
        parts.append(_tier_heading(tier, len(tiers)) + ":")
        named, rest = tier.keys[:OVERVIEW_NAMES_PER_TIER], tier.keys[OVERVIEW_NAMES_PER_TIER:]
        parts.append("NAME ALOUD:")
        parts.extend(f"- {_pitch_body(by_id[key], with_comparison=False)}" for key in named)
        if rest:
            parts.append("ALSO IN THIS TIER (do not read these out unless the guest asks about one):")
            parts.extend(_compact_line(by_id[key]) for key in rest)
    return "\n".join(parts)


def _render_options(result: RecommendationResult) -> str:
    options = result.ordered_options()
    mode = result.presentation
    if mode == "tiers":
        return _render_tiers(result, options)
    if mode == "overview":
        return _render_overview(result, options)
    return _render_list(result, options)


def _missing_location_text(location: str, areas: list[str]) -> str:
    if not areas:
        return (
            f"We don't have a property in or near {location}. Do not name any other area or place. Say so "
            "plainly and offer to connect them with the host."
        )
    return (
        f"We don't have a property in or near {location}. We do have properties in: {', '.join(areas)}. "
        "Name only places from this list. Never name any other area. If the guest asks for one not listed, "
        "say we don't have it. Say so plainly and offer to look at one of these instead -- do NOT hand the "
        "guest to the host just because this area isn't covered. Only if they'd rather not look elsewhere, "
        "offer to connect them with the host."
    )


_BAND_WHY = {
    "derived_cheap": "the guest asked for a cheap stay with no figure, so this is the lowest the host has here",
    "derived_premium": "the guest asked for the best, so this is the top of what the host has here",
    "stated_ceiling": "the options nearest the guest's figure",
    "stated_around": "the options around the guest's figure",
}


def _band_line(result: RecommendationResult) -> str:
    band = result.price_band
    if band is None or not result.options:
        return ""
    unit = "for the whole stay" if result.budget is not None and result.budget.basis == "total_stay" else "per night"
    span = _rupees(band.floor) if band.floor == band.ceil else f"{_rupees(band.floor)} to {_rupees(band.ceil)}"
    per_person = ""
    if result.party_size and result.party_size > 1 and unit == "per night":
        a, b = band.floor / result.party_size, band.ceil / result.party_size
        each = _rupees(a) if round(a) == round(b) else f"{_rupees(a)} to {_rupees(b)}"
        per_person = f" For {result.party_size} guests that is about {each} each a night."
    return (
        f"\nPRICE BAND: every option above sits between {span} {unit} ({_BAND_WHY[band.source]}).{per_person} "
        "Say these figures only; do not name a cheaper or dearer option from this search, and never make up a "
        "range. Shape of the reply: the options above (they all sit in this one band, so a short list or one "
        "sentence), then ONE short sentence about the tier-up option only if one is listed below, then exactly "
        "ONE question."
    )


def _did_you_mean_text(heard: str, places: list[str], outcome: str) -> str:
    if outcome == "confident" and len(places) == 1:
        ask = f'Ask once, in one short question: "Did you mean {places[0]}?"'
    else:
        ask = f'Ask once, in one short question, which they meant: {_join_natural(places)}.'
    return (
        f'No property was found for "{heard}", but it sounds like a place the host does have. {ask} '
        "Do NOT say we have nothing there, do not name any other place, and do not search again or recommend "
        "anything until they answer. If they say it was a different place, say we may not cover it and offer to "
        "connect them with the host."
    )


def render_recommendation_text(result: RecommendationResult) -> str:
    if result.failed:
        return RECOMMENDATION_FAILED_TEXT
    budget = result.budget
    if budget is not None and budget.clarification is not None:
        return _clarification_text(budget)
    budget_line = f"\nBudget applied: {_budget_phrase(budget)}." if budget is not None else ""
    near_lines = (
        [_format_near_budget_line(card, budget) for card in result.near_budget] if budget is not None else []
    )
    if result.upsell is not None and result.price_band is not None and result.teaser_delta:
        near_lines.append(_format_teaser_line(result.upsell, result.upsell_reason, result.teaser_delta))
    elif budget is not None and result.upsell is not None:
        near_lines.append(_format_upsell_line(result.upsell, result.upsell_reason, budget))
    if result.gathering_blocked and not result.options:
        return (
            "None of the properties that fit this group allow a party or event under the host's policy. Say so "
            "plainly; do not suggest any property for the party. Offer to connect them with the host, or to look "
            "at a plain stay without the party."
        )
    if result.not_found and result.suggested_places:
        return _did_you_mean_text(result.missing_location_heard, result.suggested_places, result.suggestion_outcome)
    if result.not_found and result.missing_location:
        return _missing_location_text(result.missing_location, result.available_areas)
    if result.not_found:
        if budget is not None:
            return (
                f"No property matches these criteria within that budget.{budget_line}\nSay so plainly and offer "
                "to widen the budget or other criteria; if they'd rather not, offer to connect them with the host."
            )
        return _NOT_FOUND_TEXT
    if not result.options:
        # Availability-first recommendations, Implementation 3: zero clean
        # ("full") matches but at least one "partial" one exists -- this is
        # NOT the same as not_found (a property genuinely does exist), so
        # the fixed not_found text ("let me connect you with the host
        # directly") would be misleading here. Speak the partial-availability
        # facts instead of the normal per-option pitch lines.
        lines = [_format_partial_availability_line(entry) for entry in result.partially_available]
        if not lines and not near_lines:
            return _NOT_FOUND_TEXT
        if near_lines:
            lines = [
                "Nothing is within the guest's budget -- say that first, then offer these as the closest alternatives.",
                *near_lines,
                *lines,
            ]
        return "\n".join(lines) + budget_line

    # One property per line, newline-joined -- never " | "-joined. Real
    # property names routinely contain a literal "|" themselves (e.g.
    # imported Airbnb titles like "Azure 1bhk | 5 mins walk to beach |
    # Pause Project"); a newline can never appear inside a single-line DB
    # field, so it can't collide with a name's own delimiters the way " | "
    # did (confirmed live 2026-07-27).
    #
    # The intro line is a cue for the model's *tone*, not a script to read
    # verbatim -- GOLDEN_RULES already instructs it to turn this into a
    # warm, natural pitch rather than reciting a list (see the
    # "conversational warmth" rule in system_prompt.py). Phase 2.6: the
    # exact wording is now driven by recommendation_confidence (a
    # deterministic mapping from real signals, not a new judgment call) --
    # the underlying facts below (names/prices/capacity/reasons) are
    # completely unchanged regardless of which intro is chosen, only the
    # framing language differs.
    # combo_note belongs to the options themselves ("book two of these
    # together"), so it's appended right after them, never after a
    # near-budget/steeper line.
    text = _render_options(result) + result.combo_note
    if near_lines:
        text += "\n" + "\n".join(near_lines)
    text += budget_line + _band_line(result) + _offer_line(result)
    # Availability-first recommendations, Implementation 3: at least one full
    # match exists AND at least one partial one -- append the partial facts
    # after the main pitch rather than dropping them, so the agent still has
    # the option to mention "there's also X, but it has a conflicting
    # booking" if the guest asks for more options. Kept structurally separate
    # from the numbered options list (never merged into format_property_pitch_line's
    # own per-option line) so it can't be mistaken for a clean recommendation.
    if result.partially_available:
        partial_lines = [_format_partial_availability_line(entry) for entry in result.partially_available]
        text += "\n" + "\n".join(partial_lines)
    return text
