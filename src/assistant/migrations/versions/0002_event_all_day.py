"""Add events.all_day and work it out for events that already exist.

Revision ID: 0002_event_all_day
Revises: 0001_initial
Create Date: 2026-12-16

A structure change that also converts existing data: an existing event counts
as all-day if, in its own time zone, it starts at midnight and lasts a whole
number of days. Downgrade simply removes the column (no data is lost that the
older release could have used).
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from alembic import op

revision = "0002_event_all_day"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def _is_all_day(start_text: str, end_text: str, zone: str) -> bool:
    start = datetime.fromisoformat(start_text).astimezone(ZoneInfo(zone))
    end = datetime.fromisoformat(end_text).astimezone(ZoneInfo(zone))
    starts_at_midnight = (start.hour, start.minute, start.second) == (0, 0, 0)
    whole_days = (end - start) % timedelta(days=1) == timedelta(0)
    return starts_at_midnight and whole_days and end > start


def upgrade() -> None:
    with op.batch_alter_table("events") as batch:
        batch.add_column(sa.Column("all_day", sa.Boolean, nullable=False, server_default=sa.false()))

    conn = op.get_bind()
    rows = conn.execute(sa.text('SELECT id, start, "end", timezone FROM events')).fetchall()
    for row in rows:
        if _is_all_day(row.start, row.end, row.timezone):
            conn.execute(sa.text("UPDATE events SET all_day = 1 WHERE id = :id"), {"id": row.id})


def downgrade() -> None:
    with op.batch_alter_table("events") as batch:
        batch.drop_column("all_day")
