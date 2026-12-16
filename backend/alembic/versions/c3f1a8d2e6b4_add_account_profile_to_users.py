"""add account_profile to users

Revision ID: c3f1a8d2e6b4
Revises: a7c2e5f9b1d3
Create Date: 2026-12-15 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c3f1a8d2e6b4'
down_revision: Union[str, None] = 'a7c2e5f9b1d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # The server default backfills every existing host to the behaviour they already have.
    op.add_column('users', sa.Column('account_profile', sa.String(length=16), server_default='str_host', nullable=False))


def downgrade() -> None:
    op.drop_column('users', 'account_profile')
