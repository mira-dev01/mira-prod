"""How an account is served: a small registry of profiles, keyed by User.account_profile.

"str_host" is every host's behaviour before profiles existed, and the fallback for any value we do not know -- so a
host on it gets exactly the prompt, facts and tool results they always got. "hotel" is one hotel whose room types
are the things a guest books: each room type is still one Property row (its own price, photos and calendar), but
the agent speaks of ONE hotel with several room types, never of "properties" or places to compare.

A profile changes behaviour only through the hooks below; each one returns the str_host answer ("" / True / the
text unchanged) for a host on str_host, so call sites can use them without asking which profile applies.
"""

import uuid
from dataclasses import dataclass

STR_HOST = "str_host"
HOTEL = "hotel"


@dataclass(frozen=True)
class Profile:
    id: str
    # Said after every room rate a tool hands the agent ("per night, excluding tax"). "" = nothing added.
    quote_note: str = ""
    # Whether a property's max_guests is spoken (as a fact, and as "sleeps N" in the Lead Agent's list). A hotel
    # does not say it until the occupancy of each room type is confirmed.
    speaks_max_guests: bool = True
    # Whether a property's bedroom_count (and per-room guest limit, if on file) is stated as a knowledge-base fact.
    states_bedroom_count: bool = False
    # Whether an in-stay request may be handed to ANY caretaker the host has, not only one set up on the room type
    # the call is about (a hotel call is rarely tied to one room type).
    hotel_wide_caretaker: bool = False


_PROFILES: dict[str, Profile] = {
    STR_HOST: Profile(STR_HOST),
    HOTEL: Profile(
        HOTEL, quote_note="excluding tax", speaks_max_guests=False, states_bedroom_count=True,
        hotel_wide_caretaker=True,
    ),
}


def profile_for(host) -> Profile:
    """The host's profile; an unknown or missing value is str_host, never an error."""
    return _PROFILES.get(getattr(host, "account_profile", None) or STR_HOST, _PROFILES[STR_HOST])


def is_hotel(host) -> bool:
    return profile_for(host).id == HOTEL


async def profile_for_user_id(db, user_id: uuid.UUID | None) -> Profile:
    """Same, from a user id. Never raises: a failed lookup means str_host."""
    if user_id is None:
        return _PROFILES[STR_HOST]
    try:
        from app.models.user import User

        return profile_for(await db.get(User, user_id))
    except Exception:
        return _PROFILES[STR_HOST]


def with_quote_note(text: str, profile: Profile, amount_phrase: str) -> str:
    """`text` unchanged on str_host; on a hotel, the note is put right after the first spoken amount phrase."""
    if not profile.quote_note or amount_phrase not in text:
        return text
    return text.replace(amount_phrase, f"{amount_phrase} ({profile.quote_note})", 1)


_HOTEL_SECTION = """
HOTEL: you answer for one hotel, {hotel}. It is a single building at a single address. The things in your tools called
"properties" are this hotel's ROOM TYPES, so always say "room type", "room" or "suite", never "property".
- Never ask where the guest wants to stay and never compare places or mention other hotels. The guest chooses a room
  type here. Use recommend_properties only to list or compare these room types.
- Every room rate is per night EXCLUDING tax. Always say "plus taxes" or "excluding tax" when you give one, and never
  state a tax percentage.
- Availability is confirmed by the hotel team: say the dates look open and the team will confirm. Never promise a
  particular room.
- Anything a hotel front desk is asked (check-in and check-out, Wi-Fi, laundry, room service, breakfast, pool, cafe,
  parking, extra bed, distances, ID, children, smoking, celebrations) is answered ONLY from search_faq. If it is not on
  file, say so and offer to have the front desk follow up.
- A guest who is already staying and asks for something (towels, cleaning, a repair): call escalate_to_host. Say it has
  been passed to the hotel team only after the tool succeeds. If it fails, never say it has been passed on:
  tell the guest exactly what the tool's failure message says.
- Give the Wi-Fi password only to someone who says they are staying at the hotel. Say it exactly as the fact gives it.
"""


def prompt_section(host) -> str:
    """The hotel's rules for the prompt; "" for every other profile (so their prompt is unchanged)."""
    if not is_hotel(host):
        return ""
    hotel = getattr(host, "business_name", None) or getattr(host, "name", None) or "this hotel"
    return _HOTEL_SECTION.format(hotel=hotel)
