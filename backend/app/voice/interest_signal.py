"""Is the guest losing interest after hearing options? -- pure, no I/O (R12, S4).

"Hmm, chalo dekhte hain" after two options means "not now", and pushing another question only loses the
guest. This reads ONE guest turn and says whether it is a clear non-committal brush-off ("low"), a bare
acknowledgement with nothing behind it ("ack"), a real sign of interest ("high": asks a price, dates, an
amenity, says book), or nothing in particular ("neutral"). ConversationState keeps the running score; this
module never decides what Mira says.

Phrase lists are data, in English, Hinglish (Roman) and Hindi (Devanagari). A positive signal always wins:
"okay, but what about the dates?" is interest, not a brush-off.
"""

import re
from typing import Literal

Interest = Literal["low", "ack", "high", "neutral"]

_NON_WORD = re.compile(r"[^\wऀ-ॿ]+")

# A clear brush-off, whole or in part.
_LOW_PHRASES = (
    # English
    "i will think", "ill think", "i'll think", "let me think", "will think about", "think about it",
    "i will let you know", "ill let you know", "i'll let you know", "let you know", "will get back",
    "get back to you", "let me check", "i will check", "ill check", "i'll check", "maybe later", "not right now",
    "not now", "will see", "we will see", "let's see", "lets see", "just looking", "just browsing",
    "just checking", "just exploring",
    # Hinglish
    "dekhte hain", "dekhte hai", "dekh lete hain", "dekh lenge", "dekhenge", "chalo dekhte", "baad mein batata",
    "baad mein batati", "baad me batata", "baad me batati", "baad mein bataunga", "baad mein bataungi",
    "baad mein baat", "baad me baat", "soch ke batata", "soch ke batati", "soch kar batata", "soch kar batati",
    "sochna padega", "sochna hoga", "soch lete hain", "soch lenge", "sochte hain", "abhi nahi", "abhi rehne do",
    "phir baat karte", "fir baat karte", "phir dekhte", "fir dekhte", "pooch ke batata", "puch ke batata",
    "ghar pe puch", "ghar mein puch", "family se puch",
    # Hindi (Devanagari)
    "देखते हैं", "देखते है", "देख लेते हैं", "देख लेंगे", "चलो देखते", "बाद में बताता", "बाद में बताती",
    "बाद में बात", "सोचना पड़ेगा", "सोचना होगा", "सोच के बताता", "सोच के बताती", "सोच कर बताता",
    "सोच कर बताती", "अभी नहीं", "फिर बात करते", "घर पे पूछ", "घर में पूछ",
)

# Bare acknowledgements: they say "I heard you", not "I want it". Only these exact short replies count.
_ACK_WORDS = {
    "hmm", "hm", "hmmm", "mm", "mhm", "okay", "ok", "k", "kk", "fine", "sure", "right", "alright", "i see",
    "oh", "oh okay", "okay okay", "ok ok", "ok fine", "hmm okay", "hmm ok", "achha", "accha", "acha", "achcha",
    "theek hai", "thik hai", "theek hai theek hai", "haan", "han", "haan ji", "ji", "ji haan", "hmm theek hai",
    "hmm achha", "hmm accha", "ok theek hai", "okay theek hai", "chalo", "chalo theek hai",
    "ठीक है", "अच्छा", "हम्म", "हाँ", "हां", "हां जी", "जी", "ओके", "ठीक", "हम्म ठीक है", "अच्छा ठीक है",
}

# Anything that says the guest is working toward a booking.
_HIGH_RE = re.compile(
    r"\b(book|booking|reserve|confirm|how much|kitne|kitna|kitni|price|prices|pricing|rate|rates|cost|charge|"
    r"charges|available|availability|dates?|check in|check out|checkin|checkout|tomorrow|weekend|pool|"
    r"amenit\w*|wifi|parking|kitchen|pets?|breakfast|cancel\w*|refund|advance|payment|pay|discount|offer|"
    r"photos?|pictures?|send me|whatsapp|address|location|where|how far|capacity|bedrooms?|rooms?|"
    r"kab|kaise|kahan|kya|kaun sa|which one|tell me more|more about|details|"
    r"nights?|raat|people|guests?)\b"
    r"|कितने|कितना|कितनी|बुक|किराया|कीमत|रेट|उपलब्ध|तारीख|कब|कहाँ|कहां|पूल|वाईफाई|फोटो|तस्वीर|डिटेल|रात|लोग",
    re.IGNORECASE,
)


def _clean(text: str) -> str:
    return _NON_WORD.sub(" ", (text or "").lower()).strip()


def classify(text: str | None) -> Interest:
    """One guest turn -> low / ack / high / neutral."""
    cleaned = _clean(text or "")
    if not cleaned:
        return "neutral"
    if _HIGH_RE.search(cleaned):
        return "high"
    padded = f" {cleaned} "
    if any(f" {p} " in padded or p in cleaned for p in _LOW_PHRASES):
        return "low"
    if cleaned in _ACK_WORDS:
        return "ack"
    return "neutral"


# Score a "low" turn adds, a bare acknowledgement adds, and where the hand-off offer is triggered.
LOW_SCORE = 2
ACK_SCORE = 1
HANDOFF_THRESHOLD = 2
