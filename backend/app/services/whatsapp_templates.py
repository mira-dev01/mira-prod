"""WhatsApp message templates: WHERE TO PASTE EACH TEMPLATE'S SID, and the one function that sends them.

Why templates at all: WhatsApp only delivers a free-text message from a business to someone who has messaged
that business in the last 24 hours (Twilio error 63016 otherwise). A guest who has just PHONED has not, so
every message Mira sends after a call (photos, property lists, ...) must go as an approved template.

HOW TO USE THIS FILE
  1. In the Twilio console (Messaging -> Content Template Builder) create one template per entry in
     TEMPLATES below. Copy its `body` EXACTLY (including the {{1}}, {{2}} ... placeholders and line breaks),
     choose category "Utility", language English, and submit it for WhatsApp approval.
  2. When Twilio shows the template's Content SID (it starts with "HX"), paste it into the matching
     constant in the block marked "PASTE THE SIDs HERE" just below.
  3. Redeploy. Nothing else to configure. A template whose SID is still "" is simply not used: that message
     goes out as free text instead (works only inside the 24-hour window) and, if WhatsApp refuses it, the
     host gets a ticket to send it by hand -- the same behaviour as before templates existed.

Run `python -m app.services.whatsapp_templates` to print every template (name, category, body, what each
{{n}} must hold) ready to copy into the Twilio console.

RULES THE TEMPLATE BODIES FOLLOW (WhatsApp rejects a template that breaks them): a body never starts or ends
with a {{n}}; placeholders are numbered {{1}}, {{2}} ... without gaps; and a VALUE sent for a placeholder is a
single line (no line breaks, tabs or runs of 4+ spaces) -- `clean_value` below guarantees that.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass


logger = logging.getLogger(__name__)

# =====================================================================================================
#  PASTE THE SIDs HERE  (one per template; leave "" until the template is approved)
#  Each starts with "HX" and is shown next to the template in the Twilio console.
# =====================================================================================================

# --- ALL HOSTS: photos and property lists ----------------------------------------------------------
PHOTOS_SID = "HXd24159ea2cae50b655508e061d39b3b3"                       # photos of ONE property (a link to its gallery page)
SHORTLIST_SID = "HXf5d4166bdda8c729751698d00314e93f"                    # the list of every property recommended on the call + one link with their photos

# --- ALL HOSTS: busy line + host alerts ------------------------------------------------------------
# These four are not in TEMPLATES below: their bodies live in scripts/create_*_template.py (two have a
# dashboard button) and each caller builds its own plain-text fallback. "" = that plain-text fallback.
BUSY_RECOVERY_SID = "HX02e0139a6bb81225ed92d0b3efea7b74"   # mira_busy_recovery: guest's call was rejected as busy -> numbered menu
AVAILABILITY_SID = "HXc49915f7f771c6f32142739573901deb"    # mira_availability: that guest, once the line is free again
ESCALATION_SID = "HXdf0bc43de0842a2de1745345d714a1c7"      # mira_escalation: host alert (escalation / missed call), "Go to Dashboard" button
GUEST_CALLING_SID = ""                                     # mira_guest_calling: host alert "a guest is calling Mira now" + Take Call link


@dataclass(frozen=True)
class Template:
    key: str
    sid_const: str  # the name of the constant above that holds this template's SID
    purpose: str
    body: str  # EXACTLY what to create in the Twilio console
    variables: tuple[str, ...]  # what {{1}}, {{2}} ... hold, in order

    @property
    def sid(self) -> str:
        """The SID pasted above ("" = not set up yet). Read at send time, so a change takes effect at once."""
        return str(globals().get(self.sid_const) or "").strip()


TEMPLATES: dict[str, Template] = {
    t.key: t
    for t in (
        # -- all hosts: photos and lists -------------------------------------------------------
        Template(
            "photos",
            "PHOTOS_SID",
            "Photos of one property (a gallery link)",
            "Hi {{1}}, here are the photos of {{2}} you asked for: {{3}}\n\n"
            "Reply here if you would like to know anything else.\n\n"
            "Sent by {{4}} via Mira.",
            (
                "guest's first name",
                "property name",
                "the gallery link",
                "the host's business name",
            ),
        ),
        Template(
            "shortlist",
            "SHORTLIST_SID",
            "Every property recommended on the call, with one link to see them all with photos",
            "Hi {{1}}, here are the stays we talked about: {{2}}.\n\n"
            "See the details and photos of each one here: {{3}}\n\n"
            "Reply here if you would like to know anything else.\n\n"
            "Sent by {{4}} via Mira.",
            (
                "guest's first name",
                "the properties on ONE line, e.g. 1) Villa Aura, Goa 2) Hill Haven, Manali",
                "the link to the list page (all properties with photos)",
                "the host's business name",
            ),
        ),
    )
}

_WS = re.compile(r"\s+")
MAX_VALUE_CHARS = 600


def clean_value(value) -> str:
    """One line a template placeholder will accept: line breaks, tabs and runs of spaces collapse to one
    space, it is never empty (WhatsApp refuses an empty value) and never longer than MAX_VALUE_CHARS."""
    text = _WS.sub(" ", str(value if value is not None else "")).strip()
    return (text[: MAX_VALUE_CHARS - 1].rstrip() + "…") if len(text) > MAX_VALUE_CHARS else (text or "-")


async def send(to_phone: str, key: str, values: list, *, fallback_text: str) -> str | None:
    """Sends the template `key` to a guest. `values` fill {{1}}, {{2}} ... in order. Returns the message sid
    once WhatsApp accepted it, or None when it did not (the caller then tells the host).

      * SID set  -> the approved template (works for any guest, any time).
      * SID ""   -> `fallback_text` as free text (only reaches a guest inside the 24-hour window).
      * the template itself failing (not approved yet, wrong variable count) -> one free-text try with
        `fallback_text`, and the failure is logged so it is noticed.

    Never raises: a messaging problem must not break a live call."""
    from app.integrations import twilio_client  # here, so printing the catalog needs no server settings

    template = TEMPLATES[key]
    if template.sid:
        expected = len(template.variables)
        if len(values) != expected:
            logger.error("whatsapp template %s needs %d values, got %d", key, expected, len(values))
        else:
            try:
                result = await twilio_client.send_whatsapp_template(
                    to_phone, template.sid, {str(i): clean_value(v) for i, v in enumerate(values, start=1)}
                )
                if result.get("status") == "skipped":
                    logger.info("WhatsApp template %s to %s skipped: %s", key, to_phone, result.get("reason"))
                    return None
                if sid := result.get("sid"):
                    return sid
            except Exception:
                logger.exception("whatsapp template %s was not accepted for %s; trying free text", key, to_phone)
    return await twilio_client.send_whatsapp_tracked(to_phone, fallback_text)


def render(key: str, values: list) -> str:
    """The template's text with the values filled in. This is also the free-text fallback, so a guest sees the
    same message whichever way it reaches them."""
    text = TEMPLATES[key].body
    for i, value in enumerate(values, start=1):
        text = text.replace("{{%d}}" % i, clean_value(value))
    return text


def describe() -> str:
    """Every template as text, for copying into the Twilio console."""
    out = []
    for template in TEMPLATES.values():
        out.append(f"=== {template.key}  [{'SID set' if template.sid else 'SID NOT SET'}]  Utility, English ===")
        out.append(f"Used for: {template.purpose}")
        out.append("Body (copy exactly):")
        out.append(template.body)
        out.append("Placeholders:")
        out.extend(f"  {{{{{i}}}}} = {meaning}" for i, meaning in enumerate(template.variables, start=1))
        out.append("")
    return "\n".join(out)


if __name__ == "__main__":
    print(describe())
