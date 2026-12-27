"""one pending offer per order

Revision ID: pending_offer_uniqueness
Revises: 9329bfa6837f
Create Date: 2026-12-22 23:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'pending_offer_uniqueness'
down_revision: Union[str, Sequence[str], None] = '9329bfa6837f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # DB backstop: at most one pending offer per order (SQLite + Postgres both
    # support partial unique indexes). App guard in dispatch.create_offers is
    # the first line of defense; this is the ceiling.
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_offers_order_pending "
        "ON offers (order_id) WHERE status = 'pending'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_offers_order_pending")
