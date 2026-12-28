"""What happens when an escalation ticket cannot be raised.

High priority: the request must still reach a person. In order, stopping at the first that gets through:
the sales team on WhatsApp, the host on WhatsApp, the host by email. The developers are emailed every
time, and the call gets an `escalation_failure` row in call_quality_events (which its scorecard flags).

Runs in the background: the guest is still on the line. Nothing here raises into the call, and nothing
except the event row needs the database, which may be the thing that failed.
"""

import asyncio
import html
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from loguru import logger
from sqlalchemy.orm.attributes import flag_modified

from app.config import settings
from app.database import AsyncSessionLocal
from app.integrations import email_client, twilio_client
from app.models.call_quality_event import ESCALATION_FAILURE_RULE, CallQualityEvent
from app.models.call_session import CallSession
from app.models.property import Property
from app.models.user import User
from app.services import notification_preferences_service, whatsapp_templates
from app.utils import background

# Waits between tries: three tries in all.
_RETRY_DELAYS = (1.0, 3.0)

GUEST_REPLY = "I'm having trouble raising the ticket for this, but the team will handle your request soon."


@dataclass
class Failure:
    host_user_id: uuid.UUID
    call_session_id: uuid.UUID | None
    property_name: str | None
    reason: str
    urgency: str
    service: str  # what failed: "ticket" or "escalation"
    error: str
    guest_phone: str | None = None
    call_summary: str | None = None
    host_phone: str | None = None
    host_email: str | None = None
    # The sales team's number from the host's own settings (Settings > Host transfer number).
    sales_phone: str | None = None
    property_id: uuid.UUID | None = None
    occurred_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


# (call, what failed, why the guest asked) already being handled, so the model calling the tool again does not
# message everyone again. Per process, which is where a live call stays; bounded so it cannot grow for ever.
_handled: dict[tuple, None] = {}
_HANDLED_MAX = 1000


def _key(failure: Failure) -> tuple:
    return (failure.call_session_id, failure.service, failure.reason.strip().lower())


def raise_failure(failure: Failure) -> None:
    if failure.call_session_id is not None:
        if _key(failure) in _handled:
            return
        _handled[_key(failure)] = None
        if len(_handled) > _HANDLED_MAX:
            _handled.pop(next(iter(_handled)))
    logger.error(
        "ESCALATION FAILURE service={} call_session_id={} property={} error={}",
        failure.service,
        failure.call_session_id,
        failure.property_name,
        failure.error,
    )
    background.spawn(handle(failure))


async def handle(failure: Failure) -> None:
    # Recorded before anything is sent, so the call's scorecard sees it even if it is scored mid-way.
    await _fill_host_contacts(failure)
    event_id = await _record(failure)
    attempts: list[dict] = []
    reached_by = None
    for channel, recipient, send in _fallbacks(failure):
        if not recipient:
            attempts.append({"channel": channel, "tries": 0, "delivered": False})
            continue
        delivered, tries = await _with_retries(send, recipient)
        attempts.append({"channel": channel, "tries": tries, "delivered": delivered})
        if delivered:
            reached_by = channel
            break
    if reached_by is None:
        _handled.pop(_key(failure), None)  # nobody has it yet: a later attempt tries again
    await _email_developers(failure, attempts, reached_by)
    await _record_result(event_id, attempts, reached_by)


def _fallbacks(failure: Failure) -> list[tuple[str, str | None, Callable[[str], Awaitable[bool]]]]:
    where = failure.property_name or "your account"
    link = (
        f"{settings.frontend_base_url}/dashboard/calls/{failure.call_session_id}"
        if failure.call_session_id
        else f"{settings.frontend_base_url}/dashboard"
    )
    # Says what is true: the ticket is the thing that failed, so the details travel with the message.
    text = (
        f"URGENT: Mira could not raise a ticket for a guest request at {where}. Please check the dashboard, "
        f"then review and resolve it.\nReason: {failure.reason}\nUrgency: {failure.urgency}\n"
        f"Guest phone: {failure.guest_phone or 'not captured'}\n"
        f"Summary: {failure.call_summary or 'not available'}\n{link}"
    )

    async def whatsapp(to: str) -> bool:
        from app.services import tool_handlers  # imported here: tool_handlers imports this module

        sid = None
        # The approved template reaches someone who has not messaged the business in 24 hours; free text does not.
        if whatsapp_templates.ESCALATION_SID:
            try:
                variables = ("\U0001f534", failure.urgency.upper(), where, f"TICKET NOT RAISED: {failure.reason}",
                             failure.call_summary or "Not provided", failure.guest_phone or "Not captured")
                result = await twilio_client.send_whatsapp_template(
                    to,
                    whatsapp_templates.ESCALATION_SID,
                    {str(i): whatsapp_templates.clean_value(v) for i, v in enumerate(variables, start=1)},
                )
                sid = result.get("sid")
            except Exception:
                logger.exception("escalation fallback template was refused; trying free text")
        sid = sid or await twilio_client.send_whatsapp_tracked(to, text)
        # Accepted is not delivered: outside WhatsApp's 24h window a message is accepted and then fails.
        return bool(sid) and await tool_handlers._whatsapp_was_delivered(sid)

    async def email(to: str) -> bool:
        result = await email_client.send_email(
            to, f"Action needed: guest request at {where}", text, html_body=_as_html(text)
        )
        return result.get("status") == "sent"

    return [
        ("sales_whatsapp", failure.sales_phone, whatsapp),
        ("host_whatsapp", failure.host_phone, whatsapp),
        ("host_email", failure.host_email, email),
    ]


async def _with_retries(send: Callable[[str], Awaitable[bool]], recipient: str) -> tuple[bool, int]:
    for tries, delay in enumerate((0, *_RETRY_DELAYS), start=1):
        await asyncio.sleep(delay)
        try:
            if await send(recipient):
                return True, tries
        except Exception:
            logger.exception("escalation fallback send failed (try {})", tries)
    return False, len(_RETRY_DELAYS) + 1


async def _fill_host_contacts(failure: Failure) -> None:
    """For a failure raised before the host's contacts were read."""
    if failure.host_email:
        return
    try:
        async with AsyncSessionLocal() as db:
            host = await db.get(User, failure.host_user_id)
            if host is None:
                return
            property_ = await db.get(Property, failure.property_id) if failure.property_id else None
            if property_ is not None and property_.user_id != host.id:
                property_ = None  # never name another host's property
            failure.property_name = failure.property_name or (property_.name if property_ else None)
            failure.host_phone = notification_preferences_service.host_transfer_phone(host, property_)
            failure.host_email = host.notification_email or host.email
            failure.sales_phone = notification_preferences_service.get(host).sales_phone
    except Exception:
        logger.exception("could not read host contacts for escalation failure, host {}", failure.host_user_id)


async def _email_developers(failure: Failure, attempts: list[dict], reached_by: str | None) -> None:
    subject = (
        f"[Mira HIGH] {failure.service} failed at {failure.property_name or 'unknown property'} -- "
        f"{'reached ' + reached_by if reached_by else 'NOBODY has been reached'}"
    )
    tried = "\n".join(
        f"  {a['channel']}: {'delivered' if a['delivered'] else 'failed' if a['tries'] else 'not set up'}"
        f" ({a['tries']} tries)"
        for a in attempts
    )
    # No guest phone or call summary: the developers need to find the failure, not the guest.
    body = (
        f"Call: {failure.call_session_id or 'no saved call'}\nHost: {failure.host_user_id}\n"
        f"Property: {failure.property_name or 'unknown'}\nWhen: {failure.occurred_at.isoformat()}\n"
        f"Environment: {settings.environment}\nFailed: {failure.service}\nError: {failure.error}\n"
        f"Fallbacks:\n{tried}"
    )

    async def email(to: str) -> bool:
        result = await email_client.send_email(to, subject, body, html_body=_as_html(body))
        return result.get("status") == "sent"

    for address in settings.alert_email_list:
        delivered, _ = await _with_retries(email, address)
        if not delivered:
            logger.error("could not email a developer about an escalation failure: {}", subject)


def _as_html(text: str) -> str:
    return f"<pre style='font-family:sans-serif;white-space:pre-wrap'>{html.escape(text)}</pre>"


async def _record(failure: Failure) -> uuid.UUID | None:
    if failure.call_session_id is None:
        return None
    for delay in (0, *_RETRY_DELAYS):
        await asyncio.sleep(delay)
        try:
            async with AsyncSessionLocal() as db:
                if await db.get(CallSession, failure.call_session_id) is None:
                    return None
                event = CallQualityEvent(
                    call_session_id=failure.call_session_id,
                    rule=ESCALATION_FAILURE_RULE,
                    severity="ERROR",
                    confidence=1.0,
                    turn_index=0,
                    processing_time_ms=0.0,
                    metadata_json={
                        "failed_service": failure.service,
                        "error": failure.error[:500],
                        "property": failure.property_name,
                        "urgency": failure.urgency,
                        "occurred_at": failure.occurred_at.isoformat(),
                        "attempts": [],
                        "reached_by": None,
                    },
                )
                db.add(event)
                await db.commit()
                return event.id
        except Exception:
            logger.exception("could not record escalation failure for call {}", failure.call_session_id)
    return None


async def _record_result(event_id: uuid.UUID | None, attempts: list[dict], reached_by: str | None) -> None:
    if event_id is None:
        return
    try:
        async with AsyncSessionLocal() as db:
            event = await db.get(CallQualityEvent, event_id)
            if event is None:
                return
            event.metadata_json = {**event.metadata_json, "attempts": attempts, "reached_by": reached_by}
            flag_modified(event, "metadata_json")
            await db.commit()
    except Exception:
        logger.exception("could not record how escalation failure {} was delivered", event_id)
