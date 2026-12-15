"""add advance_payment_percent to users

Revision ID: a7c2e5f9b1d3
Revises: e2b8d4f6a1c3
Create Date: 2026-12-15 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a7c2e5f9b1d3'
down_revision: Union[str, None] = 'e2b8d4f6a1c3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('advance_payment_percent', sa.Numeric(5, 2), nullable=True))


def downgrade() -> None:
    op.drop_column('users', 'advance_payment_percent')
