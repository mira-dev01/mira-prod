"""The host and properties every eval scenario talks to.

A fixed, deliberately small set, kept apart from `seed_demo.py` so a change to the
demo account can never move a scenario's expectation. It is written to the eval
database only (see app/voice/eval_mode.py's guard), never to a database that holds
a real host.

The property names are invented. The city and area names are real, public places, because area search and the
"did you mean" city check work from them.

`python -m eval.seed` creates the schema if needed and makes the host. The eval bot
calls `ensure_eval_host()` itself at start-up, so the seed is always current.
"""

import asyncio

from sqlalchemy import select, text

from app.database import AsyncSessionLocal, Base, engine
from app.models.property import Property
from app.models.user import User
from app.services.property.locality import set_locality

# Held while the schema and host are created: the suite starts several bots at once, and
# two of them creating the same tables or the same host would fail on a unique constraint.
_SEED_LOCK_KEY = 727_001

EVAL_HOST_EMAIL = "eval-host@example.invalid"
EVAL_HOST_NAME = "Eval Host"

EVAL_HOST_PHONE = "+910000000001"  # never dialled: the eval bot records WhatsApp sends instead (eval/fake_whatsapp.py)

# (name, city, locality, base_price, max_guests, amenity_tags). "Juhu" and Mumbai are deliberately absent.
EVAL_PROPERTIES = [
    ("Marigold Terrace Home", "Bengaluru", "Indiranagar", 9500, 6, ["wifi", "parking"]),
    ("Tamarind Courtyard Home", "Bengaluru", "Koramangala", 7800, 4, ["wifi"]),
    ("Bluebell Pool House", "Bengaluru", "Whitefield", 14500, 10, ["pool", "wifi", "parking"]),
    ("Pebble Studio", "Bengaluru", "HSR Layout", 4200, 2, ["wifi"]),
    ("Saffron Beach House", "Goa", "Assagao", 16000, 8, ["pool", "wifi"]),
    ("Fernleaf Cottage", "Goa", "Saligao", 8800, 4, ["wifi", "parking"]),
]


async def ensure_eval_host() -> User:
    """Create the schema, the eval host and its properties if missing. Idempotent and
    safe to call from several processes at once."""
    import app.models  # noqa: F401 -- registers every table on Base.metadata

    async with engine.connect() as lock_connection:
        await lock_connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": _SEED_LOCK_KEY})
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            return await _upsert_host_and_properties()
        finally:
            await lock_connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": _SEED_LOCK_KEY})


async def _upsert_host_and_properties() -> User:
    async with AsyncSessionLocal() as db:
        host = await db.scalar(select(User).where(User.email == EVAL_HOST_EMAIL))
        if host is None:
            host = User(email=EVAL_HOST_EMAIL, name=EVAL_HOST_NAME, business_name="Eval Stays")
            db.add(host)
            await db.flush()
        existing = {p.name: p for p in (await db.scalars(select(Property).where(Property.user_id == host.id))).all()}
        for name, city, locality, price, guests, amenities in EVAL_PROPERTIES:
            prop = existing.get(name)
            if prop is None:
                prop = Property(user_id=host.id, name=name, city=city, base_price=price, max_guests=guests)
                db.add(prop)
            set_locality(prop, locality)  # also fixes a row seeded before localities existed
            prop.amenity_tags = amenities
            prop.amenities = amenities
            prop.photos = ["https://example.invalid/photo.jpg"]
        host.phone = EVAL_HOST_PHONE
        await db.commit()
        await db.refresh(host)
        return host


if __name__ == "__main__":
    asyncio.run(ensure_eval_host())
    print(f"Eval host {EVAL_HOST_EMAIL} ready with {len(EVAL_PROPERTIES)} properties.")
