"""cart_plans.added_qty: how much of the planned quantity the app has put in the cart

A second cart add for the same run then sends only what is not in the cart yet (the cart-add
URLs add blindly).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-08 12:00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0005'
down_revision: Union[str, None] = '0004'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('cart_plans') as batch:
        batch.add_column(sa.Column('added_qty', sa.Integer(), nullable=False, server_default='0'))


def downgrade() -> None:
    with op.batch_alter_table('cart_plans') as batch:
        batch.drop_column('added_qty')
