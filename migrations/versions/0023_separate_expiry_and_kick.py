"""Separate subscription expiry from pending Telegram removals.

Revision ID: 0023
Revises: 0022
"""
from alembic import op
import sqlalchemy as sa

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("entitlements", sa.Column(
        "kick_pending", sa.Boolean(), nullable=False, server_default=sa.false(),
    ))
    op.create_index(
        "ix_entitlements_pending_kicks", "entitlements", ["active_until", "id"],
        postgresql_where=sa.text("kick_pending IS TRUE AND product_key = 'club'"),
    )


def downgrade() -> None:
    op.drop_index("ix_entitlements_pending_kicks", table_name="entitlements")
    op.drop_column("entitlements", "kick_pending")
