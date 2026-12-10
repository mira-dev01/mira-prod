"""guest_profiles.facts: what the guest told Mira, for a warmer next call

Revision ID: e2b8d4f6a1c3
Revises: d1a7c3e9b5f4
Create Date: 2026-12-09 00:00:00.000000

Additive only. Empty for every existing guest; filled after a call from the call's own Lead fields
(app/services/guest_facts.py), never from anything the model inferred.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = 'e2b8d4f6a1c3'
down_revision: Union[str, None] = 'd1a7c3e9b5f4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'guest_profiles',
        sa.Column('facts', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    )


def downgrade() -> None:
    op.drop_column('guest_profiles', 'facts')
