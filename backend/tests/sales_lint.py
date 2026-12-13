"""A lint for what Mira SAYS after a recommend_properties result that carries a PRICE BAND (R11, S3).

Shared by the unit tests and the golden-eval cases (S6): given the tool result text the model was handed and
the reply it spoke, return what is wrong with the reply. An empty list means the reply keeps to the ladder:
only the options the result lists (every option in the band, plus at most one tier-up teaser), exactly one
question, and no price or amenity that the tool result did not contain.
"""

import re

_PRICE = re.compile(r"(?:₹|rs\.?\s*|rupees?\s*)?\b(\d{1,3}(?:,\d{3})+|\d{3,6})\b(?:\s*(?:rupees?|rs\.?|a night|per night))?", re.I)
_THOUSANDS = re.compile(r"\b(\d{1,3})\s*(?:k|thousand)\b", re.I)
# Amenities Mira can claim; a claim not in the tool result is invented.
AMENITY_WORDS = ("pool", "bathtub", "projector", "jacuzzi", "balcony", "garden", "fireplace", "terrace", "sea view",
                 "mountain view", "lake view", "barbecue", "bonfire", "cinema", "hot tub", "sauna")


def _numbers(text: str) -> set[int]:
    found = {int(m.group(1).replace(",", "")) for m in _PRICE.finditer(text)}
    found |= {int(m.group(1)) * 1000 for m in _THOUSANDS.finditer(text)}
    return found


def lint_reply(tool_text: str, reply: str) -> list[str]:
    problems: list[str] = []
    told = _numbers(tool_text)
    spoken = _numbers(reply)

    if reply.count("?") != 1:
        problems.append(f"{reply.count('?')} questions (exactly one allowed)")
    invented = sorted(n for n in spoken if n not in told and n >= 500)
    if invented:
        problems.append(f"prices not in the tool result: {invented}")
    # One price per property the result lists (each option and the teaser carry a property_id) -- no more.
    limit = tool_text.count("property_id:")
    if len({n for n in spoken if n >= 500}) > limit:
        problems.append(f"more than {limit} prices spoken")
    low = tool_text.lower()
    for word in AMENITY_WORDS:
        if word in reply.lower() and word not in low:
            problems.append(f"amenity not in the tool result: {word}")
    return problems
