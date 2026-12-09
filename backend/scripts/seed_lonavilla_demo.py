"""Seeds a demo host profile for LonaVilla (lonavilla.com), a villa-rental
curator operating in Lonavala, Pawna, Khandala and Kamshet, Maharashtra,
with 20 of their real public listings (name, destination, BHK, capacity,
nightly rate and amenities pulled from lonavilla.com/villas on 2026-12-09).

Idempotent: running it again changes nothing that already exists.

Run:  python -m scripts.seed_lonavilla_demo
"""

import asyncio

from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models.property import Property
from app.models.user import User

DEMO_EMAIL = "demo@lonavilla.com"
BUSINESS = "LonaVilla"

HOUSE_RULES = (
    "Only guests listed in the booking confirmation are allowed on the property. "
    "The kitchen may be used to heat food (and for infant mothers to cook); full "
    "cooking is otherwise not permitted without the host's agreement. No "
    "cancellations or refunds within 30 days of check-in."
)

# name, destination (locality), bedroom_count, max_guests, nightly base price (INR, incl. GST), amenities
PROPERTIES = [
    ("Lake & Leaf", "Pawna", 4, 16, 26500, ["Lake view", "Private pool", "Chef service", "Barbecue", "Bathtub", "Gazebo"]),
    ("Ohana Escapes", "Pawna", 5, 20, 39220, ["Home theatre", "Private infinity pool", "Lake view", "Lawn", "Pool table", "Bonfire"]),
    ("Younity Villa", "Pawna", 8, 45, 84800, ["Lake view", "Jacuzzi", "Private pool", "Chef service", "Lawn", "Foosball"]),
    ("Casa White", "Pawna", 8, 45, 72080, ["Lake view", "Private infinity pool", "Jacuzzi", "Waterfront location", "Sports turf", "Chef service"]),
    ("God's Nest", "Pawna", 6, 18, 48745, ["Private infinity pool", "Sports turf", "Lake view", "Lawn", "Pool table", "Sports court"]),
    ("Green Garden", "Lonavala", 4, 18, 24380, ["Projector", "Mountain view", "Private pool", "Chef service", "Lawn", "Pool table"]),
    ("Nirvi", "Pawna", 6, 35, 38160, ["Lake view", "Sports turf", "Private pool", "Sports court", "Foosball", "Air hockey"]),
    ("Aqua Lake", "Kamshet", 3, 10, 21200, ["Mountain view", "Waterfront location", "Private pool", "Chef service", "Barbecue", "Bathtub"]),
    ("Sun View", "Pawna", 6, 35, 38160, ["Lake view", "Private infinity pool", "Sports turf", "Air hockey", "Barbecue", "Bathtub"]),
    ("Wisteria Way", "Pawna", 4, 20, 32330, ["Private infinity pool", "Sports turf", "Lake view", "Chef service", "Lawn", "Pool table"]),
    ("Turf Villa", "Lonavala", 6, 35, 49820, ["Indoor pool", "Fans", "En-suite bathroom"]),
    ("Leonore Villa", "Lonavala", 4, 16, 29044, ["Caretaker", "Private pool", "Valley view", "Barbecue", "Balcony", "Air conditioning"]),
    ("Amaze", "Lonavala", 4, 16, 28620, ["Private pool", "Valley view", "Barbecue", "Bathtub", "Indoor games", "Air conditioning"]),
    ("Unique Villa", "Lonavala", 4, 16, 31800, ["Home theatre", "Jacuzzi", "Private pool", "Pool table", "Table tennis", "Barbecue"]),
    ("The Top", "Lonavala", 4, 18, 19080, ["Private pool", "Jacuzzi", "Mountain view", "Barbecue", "Bathtub", "Indoor games"]),
    ("Star Meadows", "Lonavala", 3, 15, 20140, ["Private pool", "Lawn", "Barbecue", "Garden", "Outdoor seating", "Air conditioning"]),
    ("Star Luxe", "Lonavala", 4, 15, 29044, ["Private pool", "Barbecue", "Garden", "Projector", "Air conditioning", "Kitchen"]),
    ("Pinewood", "Lonavala", 6, 2, 43990, ["Private pool", "Lawn", "Pool table", "Foosball", "Barbecue"]),
    ("Pearl White", "Pawna", 5, 30, 40280, ["Jacuzzi", "Private pool", "Valley view", "Chef service", "Lawn", "Table tennis"]),
    ("Nature Vista", "Lonavala", 4, 2, 37630, ["Private pool", "Garden", "Lawn", "Barbecue", "Music system", "Indoor games"]),
]


def _usp(bhk: int, locality: str, max_guests: int, amenities: list[str]) -> str:
    highlights = ", ".join(amenities[:3]).lower()
    return f"A {bhk}-bedroom villa in {locality} with {highlights}, for up to {max_guests} guests."


async def get_or_create_host(db) -> User:
    host = await db.scalar(select(User).where(User.email == DEMO_EMAIL))
    if host is not None:
        return host
    host = User(email=DEMO_EMAIL, name=BUSINESS, business_name=BUSINESS, tier="tier_1")
    db.add(host)
    await db.commit()
    await db.refresh(host)
    return host


async def get_or_create_property(db, host: User, index: int, spec: tuple) -> Property:
    name, locality, bhk, max_guests, price, amenities = spec
    existing = await db.scalar(select(Property).where(Property.user_id == host.id, Property.name == name))
    if existing is not None:
        return existing

    property_ = Property(
        user_id=host.id,
        name=name,
        property_type="villa",
        city="Lonavala",
        locality=locality,
        locality_key=locality.lower(),
        state="Maharashtra",
        exophone=f"+91800077{index:04d}",  # placeholder DID -- never dialled, only unique
        bedroom_count=bhk,
        max_guests=max_guests,
        base_price=price,
        usp=_usp(bhk, locality, max_guests, amenities),
        house_rules=HOUSE_RULES,
        amenities=amenities,
        check_in_time="14:00",
        check_out_time="11:00",
    )
    db.add(property_)
    await db.commit()
    await db.refresh(property_)
    return property_


async def main() -> None:
    async with AsyncSessionLocal() as db:
        host = await get_or_create_host(db)
        print(f"Demo host: {DEMO_EMAIL} ({host.id})")

        for index, spec in enumerate(PROPERTIES, start=1):
            property_ = await get_or_create_property(db, host, index, spec)
            print(f"  seeded property: {property_.name} ({spec[1]}, ₹{spec[4]}/night, {property_.exophone})")

        print(f"Seeded {len(PROPERTIES)} properties for {BUSINESS}.")


if __name__ == "__main__":
    asyncio.run(main())
