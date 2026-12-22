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
    # Older releases recorded failed Telegram sends but had no due-time
    # column. Backfill only the newest still-pending key delivery for each
    # user/subscription; the worker sends the complete current active key set.
    op.execute(sa.text("""
        UPDATE key_delivery_logs AS target
        SET next_attempt_at = COALESCE(target.created_at, CURRENT_TIMESTAMP)
        WHERE target.delivered_at IS NULL
          AND target.vpn_key_id IS NOT NULL
          AND target.id = (
              SELECT MAX(pending.id)
              FROM key_delivery_logs AS pending
              WHERE pending.user_id = target.user_id
                AND pending.subscription_id = target.subscription_id
                AND pending.delivered_at IS NULL
                AND pending.vpn_key_id IS NOT NULL
          )
    """))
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
