"""Seed COMPLETED stays (bookings whose check-out has passed) for a phone number, the signal the returning-guest
discount and the relationship stage are built on. Phone calls are not stays: GuestProfile.call_count says
nothing about these."""

from datetime import timedelta

from app.models.lead import Lead
from app.utils.dates import today_ist


async def add_past_stays(db, host_id, phone, count, *, property_name="Test Villa", first=0):
    """`first` shifts the dates so two calls never produce the same stay twice."""
    for index in range(first, first + count):
        check_out = today_ist() - timedelta(days=10 + 30 * index)
        db.add(
            Lead(
                user_id=host_id,
                status="booked",
                phone=phone,
                guest_name="Past Guest",
                properties_discussed=[property_name],
                check_in=check_out - timedelta(days=2),
                check_out=check_out,
            )
        )
    await db.commit()
