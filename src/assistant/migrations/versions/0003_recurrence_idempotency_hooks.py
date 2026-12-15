"""Repeating events, safe retries of writes, and a record of hook deliveries.

Revision ID: 0003_recurrence_idempotency_hooks
Revises: 0002_event_all_day
Create Date: 2026-12-16

Existing events become one-off events (rrule NULL, no overrides), which is
exactly what they were before.
"""
import sqlalchemy as sa
from alembic import op

revision = "0003_recurrence_idempotency_hooks"
down_revision = "0002_event_all_day"
branch_labels = None
depends_on = None

TS = sa.String(32)


def upgrade() -> None:
    op.add_column("events", sa.Column("rrule", sa.String(500), nullable=True))
    op.add_column("events", sa.Column("overrides", sa.JSON, nullable=False, server_default="[]"))
    op.create_table("idempotency_keys",
                    sa.Column("key", sa.String(200), primary_key=True),
                    sa.Column("fingerprint", sa.String(64), nullable=False),
                    sa.Column("status_code", sa.Integer, nullable=False),
                    sa.Column("response", sa.JSON, nullable=False),
                    sa.Column("created_at", TS, nullable=False, index=True))
    op.create_table("hook_deliveries",
                    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
                    sa.Column("hook", sa.String(100), nullable=False, index=True),
                    sa.Column("event", sa.String(50), nullable=False),
                    sa.Column("record_id", sa.String(64), nullable=False),
                    sa.Column("status", sa.String(20), nullable=False),
                    sa.Column("exit_code", sa.Integer, nullable=True),
                    sa.Column("detail", sa.Text, server_default=""),
                    sa.Column("at", TS, nullable=False, index=True))


def downgrade() -> None:
    op.drop_table("hook_deliveries")
    op.drop_table("idempotency_keys")
    # events is not referenced by other tables, so batch mode (copy table) is safe here.
    with op.batch_alter_table("events") as batch:
        batch.drop_column("overrides")
        batch.drop_column("rrule")
