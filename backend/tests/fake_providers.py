"""TEST-ONLY stand-ins for WhatsApp (Twilio) and the availability lookup.

These live in tests/, never in app/: the product has no simulation mode. A test that wants the real messaging flow to run without real guests imports `fake_providers_on` (an autouse fixture)
and drives the fakes through this module:

    from tests import fake_providers as sim
    from tests.fake_providers import fake_providers_on  # noqa: F401  (autouse fixture)

    await sim.set_down("messaging", True)        # WhatsApp is unreachable
    sim.messages()                               # every WhatsApp message "sent", oldest first

State is per test: the fixture resets it and restores the real functions afterwards.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

import pytest

from app.integrations import twilio_client
from app.services import calendar_service

TARGETS = ("messaging", "calendar")


class SimulatedOutage(Exception):
    """A fake service is switched down. Raised where the real one would fail."""


@dataclass
class Message:
    to_phone: str
    body: str
    status: str = "sent"
    kind: str = "text"
    content_sid: str | None = None
    variables: dict = field(default_factory=dict)


_messages: list[Message] = []
_down: dict[str, bool] = {t: False for t in TARGETS}


def reset() -> None:
    _messages.clear()
    for target in TARGETS:
        _down[target] = False


def messages() -> list[Message]:
    return list(_messages)


def message_bodies() -> list[str]:
    return [m.body for m in _messages]


async def set_down(target: str, down: bool) -> None:
    if target not in TARGETS:
        raise ValueError(f"unknown target {target!r}")
    _down[target] = down


# -- what replaces twilio_client ---------------------------------------------------------------------------


def _record(to_phone: str, body: str, kind: str, **extra) -> str:
    down = _down["messaging"]
    message = Message(to_phone=to_phone, body=body, status="failed" if down else "sent", kind=kind, **extra)
    _messages.append(message)
    if down:
        raise twilio_client.TwilioError("WhatsApp is switched down for this test")
    return f"SM{uuid.uuid4().hex[:30]}"


async def _send_whatsapp_message(to_phone: str, body: str, timeout: float = 15.0) -> dict:
    return {"status": "sent", "sid": _record(to_phone, body, "text"), "twilio_status": "delivered"}


async def _send_whatsapp_template(to_phone: str, content_sid: str, content_variables: dict, timeout: float = 15.0) -> dict:
    sid = _record(
        to_phone, f"[template {content_sid}] {content_variables}", "template", content_sid=content_sid, variables=dict(content_variables)
    )
    return {"status": "sent", "sid": sid, "twilio_status": "delivered"}


async def _fetch_message_status(message_sid: str, timeout: float = 10.0):
    return "delivered", None


@pytest.fixture(autouse=True)
def fake_providers_on(monkeypatch):
    """Replaces WhatsApp with in-memory fakes for the test."""
    reset()
    monkeypatch.setattr(twilio_client, "send_whatsapp_message", _send_whatsapp_message)
    monkeypatch.setattr(twilio_client, "send_whatsapp_template", _send_whatsapp_template)
    monkeypatch.setattr(twilio_client, "fetch_message_status", _fetch_message_status)

    # The calendar is the host's own data, not a third party: "down" here means the availability lookup raises,
    # which is how a database or iCal-feed failure would reach the tool.
    def _guard_calendar(name: str) -> None:
        real = getattr(calendar_service, name)

        async def guarded(*args, **kwargs):
            if _down["calendar"]:
                raise SimulatedOutage("the availability service is switched down for this test")
            return await real(*args, **kwargs)

        monkeypatch.setattr(calendar_service, name, guarded)

    _guard_calendar("scope_availability")
    _guard_calendar("is_available")
    yield
    reset()


__all__ = ["fake_providers_on", "SimulatedOutage"]
