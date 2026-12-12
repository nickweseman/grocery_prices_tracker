"""slot_checks: Amazon same-day delivery state over the day

Approved 2026-12-12: Amazon's same-day grocery slots open overnight or early morning and run out
during the day. A timed check (one product page) and each Amazon list export record what they saw.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-12 12:00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0007'
down_revision: Union[str, None] = '0006'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'slot_checks',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('checked_at', sa.DateTime(), nullable=False),
        sa.Column('source', sa.String(), nullable=False),
        sa.Column('state', sa.String(), nullable=False),
        sa.Column('asin', sa.String(), nullable=True),
        sa.Column('detail', sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_slot_checks_checked_at', 'slot_checks', ['checked_at'])


def downgrade() -> None:
    op.drop_index('ix_slot_checks_checked_at', table_name='slot_checks')
    op.drop_table('slot_checks')
