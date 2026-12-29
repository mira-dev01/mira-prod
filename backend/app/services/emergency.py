"""Which problems are emergencies: fire and gas, accidents, medical trouble and break-ins. The host's ticket is
tagged "emergency" for these whatever urgency the model chose, so they are dealt with first.

Deliberately about something happening, not the word alone: "is there a gas stove" is an ordinary question."""

import re

_EMERGENCY = re.compile(
    r"gas (leak|smell)|smell\w* (of |like )?gas|gas ki (badbu|smell)|"
    r"on fire|caught fire|there'?s (a )?fire\b|there is a fire\b|aag lag|"
    r"there'?s smoke|there is smoke|smoke (is )?(coming|everywhere|in (the|our))|short circuit|"
    r"electric shock|electrocut|"
    r"accident|injur|bleeding|fracture|drown|burnt badly|"
    r"faint(ed|ing)?\b|feels? faint|unconscious|not breathing|can'?t breathe|chest pain|heart attack|seizure|"
    r"stroke\b|poison|ambulance|medical|need a doctor|"
    r"broke in|break[ -]in\b|intruder|attacked|assault|"
    r"behosh|khoon beh|saans nahi|chot lag|"
    r"गैस (लीक|की बदबू)|आग लग|धुआं|बेहोश|खून|एक्सीडेंट|दुर्घटना|सांस नहीं|"
    r"\bemergency\b(?! (contact|number|exit))",
    re.IGNORECASE,
)


def is_emergency(*texts: str | None) -> bool:
    return any(_EMERGENCY.search(text) for text in texts if text)
