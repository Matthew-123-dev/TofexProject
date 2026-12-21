"""add moniebook sync columns to menu and payment_batches

Revision ID: 20261221_add_moniebook_sync
Revises: 20261221_launch_store_and_promo
Create Date: 2026-12-21 23:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261221_add_moniebook_sync"
down_revision: Union[str, None] = "20261221_launch_store_and_promo"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("menu", sa.Column("moniebook_item_id", sa.String(80), nullable=True))
    op.add_column("menu", sa.Column("moniebook_variant_id", sa.String(80), nullable=True))
    op.add_column("menu", sa.Column("moniebook_cost_price", sa.Numeric(10, 2), nullable=True))
    op.create_index("ix_menu_moniebook_item_id", "menu", ["moniebook_item_id"])
    op.create_index("ix_menu_moniebook_variant_id", "menu", ["moniebook_variant_id"], unique=True)

    op.add_column("payment_batches", sa.Column("moniebook_sale_id", sa.String(80), nullable=True))
    op.add_column("payment_batches", sa.Column("moniebook_sync_error", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("payment_batches", "moniebook_sync_error")
    op.drop_column("payment_batches", "moniebook_sale_id")
    op.drop_index("ix_menu_moniebook_variant_id", table_name="menu")
    op.drop_index("ix_menu_moniebook_item_id", table_name="menu")
    op.drop_column("menu", "moniebook_cost_price")
    op.drop_column("menu", "moniebook_variant_id")
    op.drop_column("menu", "moniebook_item_id")
