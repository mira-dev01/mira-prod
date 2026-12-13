"""Guest-text-safe fields for diagnostic log lines (docs/prompt-and-cold-start.md, Phase L).

A diagnostic line often wants to say WHICH question or word was involved, but a guest's words can hold a name or
a phone number and INFO logs are retained. So by default a line carries only the length and a short hash (enough to
tell two lines are about the same text); the text itself, with digit runs masked, is included only while
`DIAGNOSTIC_LOG_TEXT=1` -- switch it on for a test call, off again afterwards.
"""

import hashlib
import re

from app.config import settings

_DIGIT_RUN = re.compile(r"\d{4,}")


def text_field(text: str | None, limit: int = 60) -> str:
    """`"first 60 chars"` while diagnostic text is on, else `<len=N h=1a2b3c4d>`. Never raises."""
    value = " ".join((text or "").split())
    if settings.diagnostic_log_text:
        return '"' + _DIGIT_RUN.sub("#", value)[:limit].replace('"', "'") + '"'
    digest = hashlib.sha1(value.lower().encode()).hexdigest()[:8]
    return f"<len={len(value)} h={digest}>"


def key_tail(secret: str | None) -> str:
    """The last four characters of a credential (enough to tell two keys apart), or '-' when unset."""
    return secret[-4:] if secret and len(secret) >= 8 else ("short" if secret else "-")
