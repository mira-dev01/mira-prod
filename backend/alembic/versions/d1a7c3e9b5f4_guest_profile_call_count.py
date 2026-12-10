"""guest_profiles.call_count: calls are not stays

Revision ID: d1a7c3e9b5f4
Revises: c9e4a1b7d3f2
Create Date: 2026-12-09 00:00:00.000000

`total_stays` has always counted calls that produced a Lead, not stays. `call_count` is that number under its
real name (backfilled from it); completed stays are now counted from bookings whose check-out has passed
(guest_booking_service.completed_stays). `total_stays` stays as a deprecated mirror, so this is additive only.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd1a7c3e9b5f4'
down_revision: Union[str, None] = 'c9e4a1b7d3f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('guest_profiles', sa.Column('call_count', sa.Integer(), server_default='0', nullable=False))
    op.execute("UPDATE guest_profiles SET call_count = total_stays")


def downgrade() -> None:
    op.drop_column('guest_profiles', 'call_count')
