"""Guest Memory (memory-architecture-plan.md section 1) write path -- runs
once, fire-and-forget, after a call's Lead row has already been
backfilled/cleaned up (see app/voice/pipeline.py's on_pipeline_finished).

Deliberately does NOT call any LLM for summarization. Lead.conversation_summary
is already written by the voice agent itself during the call (via the
update_lead tool -- see GOLDEN_RULES/LEAD_AGENT_INSTRUCTIONS in
system_prompt.py), so this only aggregates that pre-existing text onto the
guest's cross-call profile. A call with no Lead row (nothing the agent
captured) or no conversation_summary simply adds nothing -- not a failure,
just nothing to record.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.call_session import CallSession
from app.models.lead import Lead
from app.models.guest_profile import GuestProfile
from app.services import guest_facts
from app.utils.dates import today_ist

# Caps conversation_summaries so a very long-tenured repeat guest's profile
# doesn't grow unbounded -- only the most recent calls matter for informing
# tone/context on the next one.
MAX_CONVERSATION_SUMMARIES = 20


def set_last_property(guest: GuestProfile, property_id: uuid.UUID | None) -> None:
    """The one piece of GuestProfile.last_property_id's write contract that
    has a second caller: RecoveryService (app/services/recovery_service.py)
    needs to set it too, for a busy-rejected call that never reaches
    update_guest_memory_from_call below (no CallSession/Lead is ever created
    for a rejected call) -- see that module's own comment on why. Kept as a
    real function here (not inlined at both call sites) so GuestProfile.
    last_property_id has exactly one place its write rule ("only overwrite
    when a real property is known") lives, cleanup-pass fix for what was
    previously a direct `guest.last_property_id = property_.id` in
    recovery_service.py, duplicating knowledge of this field outside its
    owning module."""
    if property_id is not None:
        guest.last_property_id = property_id


async def update_guest_memory_from_call(
    db: AsyncSession,
    call_session_id: uuid.UUID | None,
    guest_profile_id: uuid.UUID | None,
    property_id: uuid.UUID | None,
    property_name: str | None,
    quote: dict | None = None,
) -> None:
    """property_id/property_name come from the pipeline's own closure state
    (the property this call was actually about), not re-derived from
    Lead.properties_discussed -- that field only stores human-readable
    names (see tool_handlers.py's _resolve_property_names), not ids, so it
    can't reliably round-trip to a Property row. A Lead Agent call with no
    property chosen passes both as None -- last_property_id then just
    isn't updated this call, which is correct (nothing to record)."""
    if call_session_id is None or guest_profile_id is None:
        return

    # By the call's own link first: a returning guest's lead began on an earlier call.
    lead = await db.scalar(
        select(Lead).join(CallSession, CallSession.lead_id == Lead.id).where(CallSession.id == call_session_id)
    ) or await db.scalar(select(Lead).where(Lead.call_session_id == call_session_id))
    if lead is None:
        # Lead was never created, or was deleted by delete_if_empty for
        # having no data -- nothing meaningful happened this call.
        return

    guest = await db.get(GuestProfile, guest_profile_id)
    if guest is None:
        return

    # Link the lead back to this guest profile so status/lead_temperature/
    # occasion stay single-sourced on Lead rather than duplicated here (see
    # memory-architecture-plan.md section 1.1).
    if lead.guest_profile_id is None:
        lead.guest_profile_id = guest.id

    # Sync the profile's name to whatever the guest stated THIS call, when
    # they stated one. Confirmed live (2026-07-21): a guest gave a name on
    # call 1 (only ever written to that call's own Lead.guest_name, never
    # back onto GuestProfile.name), then called again and didn't restate it
    # -- the dashboard showed a much older, stale GuestProfile.name (from
    # however this profile's name was first set) instead of what the guest
    # actually said last time. The most recently stated name is the best
    # available signal for who's actually on the phone; deliberately always
    # overwrites (not just fills a blank) so a name correction/change is
    # picked up too. A call where the guest didn't restate their name
    # (lead.guest_name is blank) leaves the existing profile name untouched.
    if lead.guest_name:
        guest.name = lead.guest_name

    if settings.relationship_warmth_enabled:
        found = {**guest_facts.extract_facts(lead, today_ist()), **guest_facts.quote_fact(quote, today_ist())}
        guest.facts = guest_facts.merge_facts(guest.facts, found, today_ist())
    guest.call_count = (guest.call_count or 0) + 1
    guest.total_stays = guest.call_count  # deprecated mirror of call_count, see GuestProfile.total_stays
    guest.last_call_at = lead.updated_at
    set_last_property(guest, property_id)

    previous = (guest.conversation_summaries or [{}])[-1].get("summary")
    if lead.conversation_summary and lead.conversation_summary != previous:  # a reused lead may bring the old one
        entry = {
            "call_session_id": str(call_session_id),
            "property_id": str(property_id) if property_id else None,
            "property_name": property_name,
            "date": lead.updated_at.isoformat() if lead.updated_at else None,
            "summary": lead.conversation_summary,
            "lead_temperature": lead.lead_temperature,
        }
        summaries = list(guest.conversation_summaries or [])
        summaries.append(entry)
        guest.conversation_summaries = summaries[-MAX_CONVERSATION_SUMMARIES:]
        guest.last_outcome = lead.lead_temperature
        if lead.next_follow_up:
            guest.last_follow_up = lead.next_follow_up

    await db.commit()
