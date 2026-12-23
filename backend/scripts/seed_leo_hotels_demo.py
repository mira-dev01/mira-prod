"""NOTE: this FULL seed creates the host and properties and OVERWRITES existing FAQ rows. For a staging or client database use
scripts/add_leo_faqs_if_missing.py instead (adds only what is missing, never overwrites). Kept for a blank demo database and
as the source of Leo's facts.

Seeds a demo HOTEL host: The Leo Hotels, Mussoorie (theleohotels.com), one Property per room type.

What goes in, and how it is labelled (the label is FaqEntry.verified_by):
  site:<url>        read from Leo's own website. Spoken.
  host_provided     given to us by the person running the demo (check-in time, Mall Road distance, Wi-Fi password).
                    Spoken. Some of these differ from Leo's own site; the policy's source_excerpt says so.
  demo_placeholder  INVENTED, only so the demo can show how a hotel's reception questions are answered (laundry, room
                    service, extra bed, ...). Spoken as fact on a call, so never present them as Leo's real terms.
                    `--remove-demo-facts` deletes exactly these rows.
  pending:<source>  facts that conflict between sources or are not confirmed. status "pending": the agent never
                    speaks them (only verified rows reach the knowledge base); the host sees them in the FAQ page.
Anything not listed here (cancellation and refund terms, pets, alcohol, visitors, parking cost, celebration prices,
pickup fees ...) is deliberately absent, so the agent says it is not on file.

Rates are the Stayflexi booking engine's room-only rate for one night on 19-20 Jan 2027 (2 adults), read on
2026-12-15, EXCLUDING tax; the agent says "excluding tax" (account_profiles). They vary a lot by date.

Idempotent: re-running converges on this data and creates nothing twice. Safe by construction: it refuses to run
unless DATABASE_URL points at the dev database or localhost.

Run (the local .env says ENVIRONMENT=production, which the app refuses to start with, so override it):
  ENVIRONMENT=development python -m scripts.seed_leo_hotels_demo --dry-run
  ENVIRONMENT=development python -m scripts.seed_leo_hotels_demo
  ENVIRONMENT=development python -m scripts.seed_leo_hotels_demo --remove-demo-facts
"""

import argparse
import asyncio
import os
import sys
from dataclasses import dataclass

from sqlalchemy import delete, func, or_, select
from sqlalchemy.engine import make_url

from app.config import settings

# --- where it may run --------------------------------------------------------------------------------------------

# The dev database's project reference (Supabase). The production database is Neon.
DEV_DB_MARKERS = ("xhxwxuhsunkbhtzfvhwr",)
# Extra non-production databases the seed may write to, named on purpose by whoever runs it (comma-separated project
# references), e.g. SEED_ALLOWED_DB_MARKERS=clmnxkrtktnkzpmjiesw for the mira-sales staging database. Neon (production)
# is refused no matter what this says.
_ENV_MARKERS_VAR = "SEED_ALLOWED_DB_MARKERS"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


class RefusedDatabase(SystemExit):
    pass


def check_database_is_dev(database_url: str) -> str:
    """Returns a printable, password-free description of the database, or raises RefusedDatabase."""
    url = make_url(database_url)
    shown = url.render_as_string(hide_password=True)
    host = (url.host or "").lower()
    if "neon" in host:
        raise RefusedDatabase(f"Refusing to run: {host} is a Neon (production) database.")
    if host in LOCAL_HOSTS:
        return shown
    extra = tuple(m.strip() for m in os.environ.get(_ENV_MARKERS_VAR, "").split(",") if m.strip())
    if any(marker in shown for marker in DEV_DB_MARKERS + extra):
        return shown
    raise RefusedDatabase(f"Refusing to run: {host or 'this database'} is not the dev database or localhost.")


# --- the data ------------------------------------------------------------------------------------------------------

DEMO_EMAIL = "demo@leohotels.com"
BUSINESS = "The Leo Hotels"
FIRST_MESSAGE = "Hello, thank you for calling The Leo Hotels in Mussoorie. I'm Mira. How can I help you today?"

DEMO_TAG = "demo_placeholder"
HOST_TAG = "host_provided"

HOME = "https://theleohotels.com/"
ABOUT = "https://theleohotels.com/about-the-resort/"
REACH = "https://theleohotels.com/how-to-reach/"
ACCOM = "https://theleohotels.com/accommodations/"
CAFE = "https://theleohotels.com/leo-cafe/"
CELEB = "https://theleohotels.com/celebrations/"
CONTACT = "https://theleohotels.com/contact/"
ATTRACT = "https://theleohotels.com/attractions/"
TERMS = "https://theleohotels.com/terms-conditions/"
ROOM_PAGES = {
    "deluxe": "https://theleohotels.com/accommodations_list/deluxe-room/",
    "skyline": "https://theleohotels.com/accommodations_list/skyline-suite-with-private-balcony/",
    "family": "https://theleohotels.com/accommodations_list/two-bedroom-family-suite-with-private-balcony/",
}
STAYFLEXI = "https://bookingengine.stayflexi.com/?hotel_id=34405&checkin=2027-01-19&checkout=2027-01-20&adults=2&rooms=1"
UPLOADS = "https://theleohotels.com/wp/wp-content/uploads/"
RATE_READ_ON = "2026-12-15"


def _site(*urls: str) -> str:
    return "site:" + " ".join(urls)


@dataclass(frozen=True)
class Room:
    key: str
    name: str
    spoken_name: str
    bedrooms: int
    base_price: int  # per night, EXCLUDING tax
    usp: str
    amenities: list[str]
    description_q: str
    description_a: str
    photos: list[str]


def _photos(prefix: str, names: list[str]) -> list[str]:
    return [f"{UPLOADS}{prefix}/{n}" for n in names]


ROOMS = [
    Room(
        key="deluxe",
        name="Deluxe Suite with Window",
        spoken_name="Deluxe Suite",
        bedrooms=1,
        base_price=3500,
        usp="A 240 sq ft suite with a king bed, a large window and valley views, and a small kitchen setup.",
        amenities=[
            "King size bed",
            "Air conditioning",
            "Free Wi-Fi",
            "Satellite TV",
            "Valley and mountain view",
            "Kitchenette with microwave and mini refrigerator",
            "Tea and coffee maker",
            "Large window",
        ],
        description_q="Tell me about the Deluxe Suite with Window",
        description_a=(
            "The Deluxe Suite with Window is a cozy 240 square foot suite with one king size bed and a large window "
            "that brings in natural light and scenic valley and mountain views. It has a small kitchen setup with a "
            "microwave and mini refrigerator, a tea and coffee maker, a flat-screen satellite TV, air conditioning "
            "and free Wi-Fi. It suits couples and solo travellers."
        ),
        photos=_photos("2025/02", ["1-1.jpg", "2-1.jpg", "3-1.jpg", "4-1.jpg", "5-1.jpg", "6-1.jpg", "7.jpg"]),
    ),
    Room(
        key="skyline",
        name="Skyline Suite with Private Balcony",
        spoken_name="Skyline Suite",
        bedrooms=1,
        base_price=4500,
        usp="A 240 sq ft suite with a king bed and a private balcony over Mussoorie's skyline and hills.",
        amenities=[
            "King size bed",
            "Private balcony",
            "Air conditioning",
            "Free Wi-Fi",
            "Satellite TV",
            "Valley and mountain view",
            "Kitchenette with microwave and mini refrigerator",
            "Work desk",
        ],
        description_q="Tell me about the Skyline Suite with Private Balcony",
        description_a=(
            "The Skyline Suite with Private Balcony is a 240 square foot suite with one king size bed and a private "
            "balcony with views of Mussoorie's skyline and the rolling hills. It has a kitchenette with a microwave "
            "and mini refrigerator, a work desk, a flat-screen satellite TV, air conditioning and free Wi-Fi. It "
            "suits couples and romantic getaways."
        ),
        photos=_photos(
            "2025/03",
            ["1-3.jpg", "2-3.jpg", "3-2.jpg", "4-1.jpg", "5-2.jpg", "6-2.jpg", "7-2.jpg", "8-1.jpg", "9-1.jpg", "10-1.jpg", "11-2.jpg"],
        ),
    ),
    Room(
        key="family",
        name="Two-Bedroom Family Suite with Private Balcony",
        spoken_name="Family Suite",
        bedrooms=2,
        base_price=6500,
        usp="A two-bedroom family suite with a living area and a private balcony with panoramic views of Mussoorie.",
        amenities=[
            "Two separate bedrooms",
            "Spacious living area",
            "Private balcony",
            "Air conditioning",
            "Free Wi-Fi",
            "Satellite TV",
            "Valley and mountain view",
            "Small kitchen setup",
        ],
        description_q="Tell me about the Two-Bedroom Family Suite with Private Balcony",
        description_a=(
            "The Two-Bedroom Family Suite with Private Balcony has two separate bedrooms, a spacious living area and "
            "a private balcony with panoramic views of Mussoorie. It has a small kitchen setup, flat-screen TVs, "
            "high-speed Wi-Fi and ample storage. It suits families, groups and longer stays."
        ),
        photos=_photos(
            "2025/03",
            ["1-4.jpg", "2-4.jpg", "3-3.jpg", "4-2.jpg", "5-3.jpg", "6-3.jpg", "7-3.jpg", "8-2.jpg", "10-2.jpg", "11-3.jpg", "12-2.jpg"],
        ),
    ),
]

# Hotel-wide knowledge: FaqEntry rows with property_id NULL, read for any question with no room type chosen yet.
# (question, answer, category, verified_by)
VERIFIED_FACTS = [
    (
        "Where is The Leo Hotels located?",
        "The Leo Hotels is in Barlowganj, Mussoorie, Uttarakhand, behind Jaypee Residency. It is in a peaceful spot "
        "away from the crowded Mall Road area.",
        "location",
        _site(HOME, ABOUT, REACH),
    ),
    (
        "How far is Mall Road?",
        "Mall Road is around 3 to 4 kilometres from the hotel.",
        "location",
        HOST_TAG,
    ),
    (
        "What room types do you have?",
        "There are three room types: the Deluxe Suite with Window, the Skyline Suite with Private Balcony, and the "
        "Two-Bedroom Family Suite with Private Balcony.",
        "rooms",
        _site(ACCOM),
    ),
    (
        "Is there a swimming pool?",
        "Yes. The hotel has a temperature-controlled indoor swimming pool that can be used all year round, whatever "
        "the weather.",
        "amenities",
        _site(HOME, ABOUT),
    ),
    (
        "Do the rooms have a kitchen?",
        "Yes. Every suite has a kitchenette or small kitchen setup with a microwave and a mini refrigerator.",
        "amenities",
        _site(HOME, ACCOM),
    ),
    (
        "Is there a restaurant or cafe?",
        "Yes, Leo Cafe is at the hotel. It serves wood-fired pizzas, freshly brewed and handcrafted coffee, "
        "continental favourites, pasta, burgers and sandwiches.",
        "dining",
        _site(CAFE),
    ),
    (
        "Is there parking?",
        "Yes, the hotel has on-site parking.",
        "amenities",
        _site(HOME),
    ),
    (
        "Is Wi-Fi available?",
        "Yes, free Wi-Fi is available in all rooms.",
        "amenities",
        _site(ACCOM),
    ),
    (
        "What is the Wi-Fi password?",
        "The Wi-Fi password is Leostays. Spell it out as: capital L, e, o, s, t, a, y, s, all one word with no spaces.",
        "amenities",
        HOST_TAG,
    ),
    (
        "How far is the airport and the railway station, and can you arrange a pickup?",
        "The nearest airport is Jolly Grant Airport in Dehradun, about 60 kilometres away, roughly 2.5 to 3 hours "
        "depending on traffic and weather. Dehradun Railway Station is about 35 kilometres away, and Haridwar "
        "Junction is about 90 kilometres away. Pickup and drop from the Dehradun airport, railway stations and "
        "nearby places can be arranged on prior request.",
        "location",
        _site(REACH),
    ),
    (
        "What attractions are nearby?",
        "Nearby are Landour Char Dukan, about 7 kilometres, Gun Hill Point, about 6.5 kilometres, reachable by "
        "ropeway or a short trek, and Kempty Falls, about 14 kilometres.",
        "location",
        _site(ATTRACT),
    ),
    (
        "Can you arrange a birthday, anniversary or candlelight dinner?",
        "Yes. The hotel arranges birthday celebrations with room decoration, balloons, themed decor and customised "
        "cakes, anniversary celebrations with romantic room decor and a special dinner, and candlelight dinners on "
        "a private balcony or in an indoor setup with a curated multi-cuisine menu. Please contact the hotel to "
        "plan one.",
        "celebrations",
        _site(CELEB),
    ),
    (
        "What are the hotel's phone number and email?",
        "You can call the hotel on +91 80066 60377, or email bookings@theleohotels.com for bookings.",
        "contact",
        _site(CONTACT, HOME),
    ),
]

# INVENTED for the demo. Removed by --remove-demo-facts.
DEMO_FACTS = [
    (
        "Do you have laundry service?",
        "Yes. Clothes handed to the front desk before 10 AM are returned the same evening. It is charged per piece.",
        "services",
    ),
    (
        "Is there room service?",
        "Yes. Room service from the Leo Cafe menu is available from 7 AM to 10 PM, delivered to your room.",
        "services",
    ),
    (
        "Can I get an extra bed?",
        "Yes, an extra bed can be added to a room for 1,000 rupees per night plus taxes, subject to availability. "
        "Please ask for it when booking.",
        "services",
    ),
    (
        "What time is breakfast?",
        "Breakfast is served at Leo Cafe from 7:30 AM to 10:30 AM.",
        "dining",
    ),
    (
        "What are the pool timings?",
        "The indoor pool is open from 7 AM to 8 PM.",
        "amenities",
    ),
    (
        "What are the cafe timings?",
        "Leo Cafe is open from 8 AM to 10:30 PM.",
        "dining",
    ),
    (
        "How often are the rooms cleaned, and can I get fresh towels?",
        "Rooms are cleaned every day between 10 AM and 2 PM. Fresh towels and other amenities can be requested at "
        "any time, and the caretaker will bring them to your room.",
        "services",
    ),
    (
        "Is there hot water and power backup?",
        "Yes. Hot water is available 24 hours a day, and the hotel has full power backup.",
        "amenities",
    ),
    (
        "Can I keep my luggage at the hotel, and is the front desk open at night?",
        "Yes. Luggage can be kept at the front desk free of charge before check-in and after check-out, and the "
        "front desk is staffed 24 hours.",
        "services",
    ),
    (
        "Can I check in early or check out late?",
        "Early check-in or late check-out depends on availability. A late check-out up to 2 PM costs 500 rupees plus "
        "taxes, and an early check-in from 9 AM costs 500 rupees plus taxes.",
        "services",
    ),
]

# Answers about one room type, spoken once that room type is chosen. (question, answer, category, source, room key)
ROOM_FACTS = [
    (
        "How many bedrooms/rooms does the Family Suite have?",
        "The Family Suite has two separate bedrooms and a spacious living area.",
        "rooms",
        _site(ROOM_PAGES["family"]),
        "family",
    ),
]

# Conflicting or unconfirmed: status "pending", never spoken. (question, answer, category, source, room key or None)
PENDING_FACTS = [
    (
        "How many rooms does the hotel have?",
        "Leo's own website says 15 rooms. Expedia is reported to say 14. Not confirmed.",
        "rooms",
        f"{HOME} {ABOUT}",
        None,
    ),
    (
        "How many guests can each room type sleep, and how many rooms of each type are there?",
        "Stayflexi shows a maximum of 4 guests for the Deluxe Suite and the Skyline Suite and 6 for the Skyline Family "
        "Suite, but the names do not match the website and the numbers are not confirmed. The number of rooms of "
        "each type is not stated anywhere.",
        "rooms",
        "https://bookingengine.stayflexi.com/?hotel_id=34405",
        None,
    ),
    (
        "What is the hotel's pincode?",
        "Leo's website gives 248122 on its home and contact pages and 248179 on its terms page. Not confirmed.",
        "location",
        f"{HOME} {CONTACT} {TERMS}",
        None,
    ),
    (
        "What are the bed and size of the Two-Bedroom Family Suite?",
        "Its spec block says '1 King Size Bed, 240 sq.ft.', which contradicts 'two separate bedrooms' in the same "
        "page. Not confirmed.",
        "rooms",
        ROOM_PAGES["family"],
        "family",
    ),
    (
        "How many guests can stay in the Family Suite?",
        "Stayflexi shows a maximum of 6 guests for the Skyline Family Suite, but that name does not match the website "
        "and the number is not confirmed.",
        "rooms",
        "https://bookingengine.stayflexi.com/?hotel_id=34405",
        "family",
    ),
]

# Hotel-wide policies (Policy rows, active). (topic, title, text, source_excerpt)
POLICIES = [
    (
        "check_in_out",
        "Check-in & check-out",
        "Check-in time is 11 AM and check-out time is 11 AM.",
        "Given by the person running the demo. Leo's own terms page says check-in 1:00 PM and check-out 11:00 AM; "
        f"Expedia says check-in from noon. ({TERMS})",
    ),
    (
        "payment",
        "Payment",
        "A minimum of 50% advance payment is needed to confirm a booking, and the balance is paid at check-in. "
        "Payment can be made by credit or debit card, UPI, bank transfer or the online payment gateway.",
        TERMS,
    ),
    (
        "age_restrictions",
        "Age and children",
        "Guests must be 18 or older to make a reservation and check in. There is no charge for children up to 5 "
        "years, who stay using the existing bedding. For children aged 6 to 11 the charge is 50% of the adult rate. "
        "Children aged 12 and over are treated as adults and charged the adult rate. Extra bedding is chargeable.",
        TERMS,
    ),
    (
        "id_requirements",
        "ID required",
        "Every guest must show a valid government-issued photo ID at check-in: Aadhaar card, driving licence, voter "
        "ID or passport. PAN cards are not accepted as ID.",
        TERMS,
    ),
    (
        # Filed under "other" with its own title: the fixed "smoking" topic is labelled "Smoking & alcohol", which would
        # make a question about alcohol look answered, and alcohol is deliberately not on file.
        "other",
        "Smoking",
        "Smoking is not allowed indoors, including in guest rooms. There are designated smoking areas on the "
        "premises. A cleaning and damage fee of 5,000 rupees is charged for smoking anywhere else.",
        TERMS,
    ),
]

RETIRED_POLICY_TOPICS = ("smoking",)

# Questions run through the knowledge base after seeding, to warm the embedding cache and to smoke-test retrieval.
DEMO_QUESTIONS = [
    "What time is check-in?",
    "What time is check-out?",
    "What is the wifi password?",
    "Is there a swimming pool?",
    "Do you have laundry service?",
    "Is there room service?",
    "Can I get an extra bed?",
    "Do you charge for children?",
    "What ID do I need to bring?",
    "How far is Mall Road?",
    "How far is the airport?",
    "Can you arrange a candlelight dinner?",
    "Is breakfast available?",
    "Are pets allowed?",
    "What is the cancellation policy?",
    "Is there parking?",
    "family suite rooms",
    "how many bedrooms in family suite",
]

# Also asked with the room type chosen, and printed in full: (room key, question).
ROOM_QUESTIONS = [
    ("family", "family suite rooms"),
    ("family", "how many bedrooms in family suite"),
]


def count_facts() -> dict[str, int]:
    verified_site = sum(1 for f in VERIFIED_FACTS if f[3].startswith("site:"))
    return {
        "verified (Leo's own site)": verified_site,
        "verified (host provided)": len(VERIFIED_FACTS) - verified_site,
        "demo placeholders (invented)": len(DEMO_FACTS),
        "pending (never spoken)": len(PENDING_FACTS) + len(ROOMS),  # + one rate-source note per room type
        "policies (active)": len(POLICIES),
        "room-type descriptions (verified)": len(ROOMS),
        "room-type answers (verified)": len(ROOM_FACTS),
    }


def rate_source_note(room: Room) -> tuple[str, str]:
    return (
        f"Where did the demo rate for the {room.spoken_name} come from?",
        f"Rs {room.base_price:,} per night EXCLUDING tax: the Stayflexi booking engine (Leo's own), room-only rate "
        f"plan, one night 19-20 Jan 2027, 2 adults, read on {RATE_READ_ON} from {STAYFLEXI}. Rates on that engine "
        "change a lot by date (the same room showed other prices for other dates). Demo value only.",
    )


# --- the seed ------------------------------------------------------------------------------------------------------


async def _get_host(db):
    from app.models.user import User

    return await db.scalar(select(User).where(User.email == DEMO_EMAIL))


async def seed(dry_run: bool, remove_demo: bool, refresh_photos: bool) -> int:
    from app.database import AsyncSessionLocal
    from app.models.faq_entry import FaqEntry
    from app.models.policy import Policy
    from app.models.property import Property
    from app.models.user import User
    from app.services.amenity_taxonomy import canonicalize_amenities
    from app.services.property.locality import set_locality

    async with AsyncSessionLocal() as db:
        host = await _get_host(db)

        if remove_demo:
            if host is None:
                print("No Leo host yet, nothing to remove.")
                return 0
            removed = await db.scalar(
                select(func.count()).select_from(FaqEntry).where(FaqEntry.user_id == host.id, FaqEntry.verified_by == DEMO_TAG)
            )
            print(f"{'Would remove' if dry_run else 'Removing'} {removed} demo placeholder fact(s).")
            if not dry_run:
                await db.execute(delete(FaqEntry).where(FaqEntry.user_id == host.id, FaqEntry.verified_by == DEMO_TAG))
                await db.commit()
                await _resync(db, host.id)
            return 0

        print(f"Host {DEMO_EMAIL}: {'exists' if host else 'will be created'}")
        for room in ROOMS:
            existing = (
                await db.scalar(select(Property).where(Property.user_id == host.id, Property.name == room.name))
                if host
                else None
            )
            print(
                f"  room type: {room.name}: Rs {room.base_price:,}/night excl. tax, {len(room.photos)} photos, "
                f"{'exists' if existing else 'will be created'}"
            )
        for label, n in count_facts().items():
            print(f"  {label}: {n}")
        print("  discount rules: none (the agent will say it only has the standard price on file)")
        if dry_run:
            print("Dry run: nothing was written.")
            return 0

        if host is None:
            host = User(email=DEMO_EMAIL, name=BUSINESS, business_name=BUSINESS, tier="tier_1")
            db.add(host)
        host.name = BUSINESS
        host.business_name = BUSINESS
        host.account_profile = "hotel"
        host.agent_first_message = FIRST_MESSAGE
        await db.commit()
        await db.refresh(host)

        properties: dict[str, Property] = {}
        for room in ROOMS:
            prop = await db.scalar(select(Property).where(Property.user_id == host.id, Property.name == room.name))
            if prop is None:
                prop = Property(user_id=host.id, name=room.name)
                db.add(prop)
            prop.display_name = room.name
            prop.spoken_name = room.spoken_name
            prop.property_type = "suite"
            prop.city = "Mussoorie"
            prop.state = "Uttarakhand"
            set_locality(prop, "Barlowganj")
            prop.bedroom_count = room.bedrooms
            prop.base_price = room.base_price
            prop.usp = room.usp
            prop.amenities = room.amenities
            prop.amenity_tags = canonicalize_amenities(room.amenities)
            prop.check_in_time = "11:00"
            prop.check_out_time = "11:00"
            await db.commit()
            await db.refresh(prop)
            properties[room.key] = prop

        await _photos_for(db, properties, refresh_photos)

        # Hotel-wide verified facts (host-provided and site), the demo placeholders, and the pending ones.
        rows = [(q, a, c, v, "verified", None) for q, a, c, v in VERIFIED_FACTS]
        rows += [(q, a, c, DEMO_TAG, "verified", None) for q, a, c in DEMO_FACTS]
        rows += [(q, a, c, f"pending:{src}", "pending", key) for q, a, c, src, key in PENDING_FACTS]
        rows += [(q, a, c, v, "verified", key) for q, a, c, v, key in ROOM_FACTS]
        for room in ROOMS:
            rows.append((room.description_q, room.description_a, "rooms", _site(ROOM_PAGES[room.key]), "verified", room.key))
            q, a = rate_source_note(room)
            rows.append((q, a, "rate_source", f"pending:{STAYFLEXI}", "pending", room.key))
        for question, answer, category, verified_by, status, room_key in rows:
            property_id = properties[room_key].id if room_key else None
            entry = await db.scalar(
                select(FaqEntry).where(
                    FaqEntry.user_id == host.id, FaqEntry.property_id == property_id, FaqEntry.question == question
                )
            )
            if entry is None:
                entry = FaqEntry(user_id=host.id, property_id=property_id, question=question, answer=answer)
                db.add(entry)
            entry.answer = answer
            entry.category = category
            entry.status = status
            entry.verified_by = verified_by[:255]

        # A policy this seed used to write under another topic is replaced, not left beside the new one.
        await db.execute(
            delete(Policy).where(
                Policy.user_id == host.id,
                Policy.property_id.is_(None),
                Policy.topic.in_(RETIRED_POLICY_TOPICS),
                Policy.source_excerpt == TERMS,
            )
        )
        for topic, title, text, excerpt in POLICIES:
            policy = await db.scalar(
                select(Policy).where(
                    Policy.user_id == host.id,
                    Policy.property_id.is_(None),
                    Policy.topic == topic,
                    Policy.status == "active",
                    *([Policy.title == title] if topic == "other" else []),
                )
            )
            if policy is None:
                policy = Policy(user_id=host.id, property_id=None, topic=topic, status="active")
                db.add(policy)
            policy.title = title
            policy.text = text
            policy.source_excerpt = excerpt
        await db.commit()

        # Read once: _embeddings expires every loaded object, and an expired attribute cannot be reloaded here.
        host_id = host.id
        room_ids = {key: prop.id for key, prop in properties.items()}
        await _resync(db, host_id)
        await _embeddings(db, host_id)
        await _warm(db, host_id, room_ids)
    return 0


async def _photos_for(db, properties, refresh: bool) -> None:
    from app.integrations import cloudinary_client

    for room in ROOMS:
        prop = properties[room.key]
        if prop.photos and not refresh:
            print(f"  photos: {room.name}: {len(prop.photos)} already saved (use --refresh-photos to redo)")
            continue
        saved: list[str] = []
        rehosted = 0
        for url in room.photos:
            hosted = await cloudinary_client.upload_image_from_url(url, folder=f"leo-hotels-demo/{room.key}")
            if hosted:
                rehosted += 1
            saved.append(hosted or url)
        prop.photos = saved
        await db.commit()
        note = "" if rehosted == len(saved) else " (the rest keep Leo's own image URL: Cloudinary is not configured or failed)"
        print(f"  photos: {room.name}: {len(saved)} saved, {rehosted} re-hosted on Cloudinary{note}")


async def _resync(db, host_id) -> None:
    from app.models.property import Property
    from app.services import faq_service

    props = list((await db.scalars(select(Property).where(Property.user_id == host_id))).all())
    for prop in props:
        await faq_service.resync_property_facts(db, prop.id)
    await faq_service.resync_property_facts(db, None)


def _no_vector(column):
    """SQL NULL or a stored JSON null: both mean the row has no embedding yet."""
    return or_(column.is_(None), func.jsonb_typeof(column) == "null")


async def _embeddings(db, host_id, timeout_s: float = 120.0) -> None:
    """Embeds every verified FAQ question, then waits for the room types' fact rows (embedded in the background by the
    resync) until none is missing one or the time is up."""
    from app.models.faq_entry import FaqEntry
    from app.models.property import Property
    from app.models.property_chunk import PropertyChunk
    from app.services import embedding_service

    entries = list(
        (
            await db.scalars(
                select(FaqEntry).where(
                    FaqEntry.user_id == host_id, FaqEntry.status == "verified", _no_vector(FaqEntry.question_embedding)
                )
            )
        ).all()
    )
    for entry in entries:
        # Only a real vector is stored: a failed call must leave the column empty so a re-run tries again.
        if (vector := await embedding_service.get_embedding(entry.question)) is not None:
            entry.question_embedding = vector
    await db.commit()

    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        db.expire_all()
        missing_chunks = await db.scalar(
            select(func.count())
            .select_from(PropertyChunk)
            .join(Property, Property.id == PropertyChunk.property_id)
            .where(Property.user_id == host_id, PropertyChunk.chunk_type == "fact", _no_vector(PropertyChunk.embedding))
        )
        if not missing_chunks or asyncio.get_running_loop().time() > deadline:
            break
        await asyncio.sleep(2)
    missing_faq = await db.scalar(
        select(func.count())
        .select_from(FaqEntry)
        .where(FaqEntry.user_id == host_id, FaqEntry.status == "verified", _no_vector(FaqEntry.question_embedding))
    )
    print(f"Embeddings: {missing_faq} verified FAQ row(s) and {missing_chunks} fact row(s) still without one.")


async def _warm(db, host_id, room_ids) -> None:
    from app.schemas.tool import SearchFaqArgs
    from app.services import tool_handlers

    print("Demo questions (each also warms the embedding cache):")
    for question in DEMO_QUESTIONS:
        result = await tool_handlers.handle_search_faq(db, SearchFaqArgs(query=question), host_id, None)
        first = str(result).strip().splitlines()[0][:110] if str(result).strip() else ""
        print(f"  {question!r} -> {first}")
    print("Room-type questions, with the room type chosen:")
    for key, question in ROOM_QUESTIONS:
        args = SearchFaqArgs(query=question, property_id=str(room_ids[key]))
        print(f"  {question!r} ->\n{await tool_handlers.handle_search_faq(db, args, host_id, None)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed The Leo Hotels demo host (dev database only).")
    parser.add_argument("--dry-run", action="store_true", help="print what would happen; write nothing")
    parser.add_argument("--remove-demo-facts", action="store_true", help="delete the invented demo_placeholder facts")
    parser.add_argument("--refresh-photos", action="store_true", help="upload the photos again")
    args = parser.parse_args(argv)

    print(f"Database: {check_database_is_dev(settings.database_url)}")
    return asyncio.run(seed(args.dry_run, args.remove_demo_facts, args.refresh_photos))


if __name__ == "__main__":
    sys.exit(main())
