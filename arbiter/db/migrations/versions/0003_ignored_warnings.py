"""ignored warnings: Needs attention notes the user chose to ignore

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-07 19:00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0003'
down_revision: Union[str, None] = '0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'ignored_warnings',
        sa.Column('item_id', sa.Integer(), nullable=False),
        sa.Column('store', sa.String(), nullable=False),
        sa.Column('message', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['item_id'], ['items.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('item_id', 'store', 'message'),
    )


def downgrade() -> None:
    op.drop_table('ignored_warnings')
