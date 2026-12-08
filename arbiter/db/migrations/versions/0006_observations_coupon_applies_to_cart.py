"""observations.coupon_applies_to_cart: False for an Amazon coupon that is for Subscribe & Save only

Approved 2026-12-08: a coupon whose badge says "applied at checkout to first order" is a
Subscribe & Save coupon (first subscription order); it lowers the S&S price, never the cart
price. Empty (older rows) means the coupon applies to the cart price.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-08 14:30:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0006'
down_revision: Union[str, None] = '0005'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('observations') as batch:
        batch.add_column(sa.Column('coupon_applies_to_cart', sa.Boolean(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('observations') as batch:
        batch.drop_column('coupon_applies_to_cart')
