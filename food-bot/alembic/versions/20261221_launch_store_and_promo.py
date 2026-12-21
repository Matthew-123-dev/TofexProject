"""add store_settings and payment_batches promo fields

Revision ID: 20261221_launch_store_and_promo
Revises: 20261124_add_packaging_fee
Create Date: 2026-12-21 22:15:00.000000

"""
from datetime import datetime, timedelta, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261221_launch_store_and_promo"
down_revision: Union[str, None] = "20261124_add_packaging_fee"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "payment_batches",
        sa.Column("delivery_discount", sa.Numeric(10, 2), nullable=False, server_default="0"),
    )
    op.add_column(
        "payment_batches",
        sa.Column("promo_label", sa.String(80), nullable=True),
    )
    store_settings_table = op.create_table(
        "store_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("manual_closed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("closed_note", sa.String(200), nullable=True),
        sa.Column("promo_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("promo_ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.bulk_insert(
        store_settings_table,
        [
            {
                "id": 1,
                "manual_closed": False,
                "closed_note": None,
                "promo_active": True,
                "promo_ends_at": datetime.now(timezone.utc) + timedelta(days=30),
            }
        ],
    )


def downgrade() -> None:
    op.drop_table("store_settings")
    op.drop_column("payment_batches", "promo_label")
    op.drop_column("payment_batches", "delivery_discount")
