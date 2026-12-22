"""Persist due times for retriable Telegram key delivery.

Revision ID: 021
Revises: 020
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "021"
down_revision = "020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "key_delivery_logs",
        sa.Column("next_attempt_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_key_delivery_logs_next_attempt_at",
        "key_delivery_logs",
        ["next_attempt_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_key_delivery_logs_next_attempt_at",
        table_name="key_delivery_logs",
    )
    op.drop_column("key_delivery_logs", "next_attempt_at")
