"""Background jobs, schedules, resumable uploads and change counters for the cache.

Revision ID: 0004_jobs_schedules_uploads
Revises: 0003_recurrence_idempotency_hooks
Create Date: 2026-12-16

Nothing existing changes. The triggers keep data_versions in step with EVERY
writer (the API, jobs, the CLI, even another program), so a cached answer can
always tell whether it is out of date.
"""
import sqlalchemy as sa
from alembic import op

revision = "0004_jobs_schedules_uploads"
down_revision = "0003_recurrence_idempotency_hooks"
branch_labels = None
depends_on = None

TS = sa.String(32)
COUNTED = ("tasks", "events", "notes")


def upgrade() -> None:
    op.create_table("jobs",
                    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
                    sa.Column("kind", sa.String(40), nullable=False, index=True),
                    sa.Column("payload", sa.JSON, nullable=False),
                    sa.Column("priority", sa.Integer, nullable=False),
                    sa.Column("status", sa.String(16), nullable=False),
                    sa.Column("run_at", TS, nullable=False),
                    sa.Column("attempts", sa.Integer, nullable=False),
                    sa.Column("max_attempts", sa.Integer, nullable=False),
                    sa.Column("reason", sa.Text, server_default=""),
                    sa.Column("last_error", sa.Text, server_default=""),
                    sa.Column("result", sa.JSON, nullable=True),
                    sa.Column("dedupe_key", sa.String(200), nullable=True),
                    sa.Column("schedule_id", sa.String(64), nullable=True, index=True),
                    sa.Column("cancel_requested", sa.Boolean, nullable=False, server_default=sa.false()),
                    sa.Column("lease_until", TS, nullable=True),
                    sa.Column("run_id", sa.String(32), nullable=True),
                    sa.Column("created_at", TS, nullable=False),
                    sa.Column("started_at", TS, nullable=True),
                    sa.Column("finished_at", TS, nullable=True, index=True))
    op.create_index("ix_jobs_next", "jobs", ["status", "priority", "run_at"])
    # At most ONE waiting/running job per dedupe key: the database itself refuses a duplicate.
    op.execute("CREATE UNIQUE INDEX ux_jobs_active_dedupe ON jobs (dedupe_key) "
               "WHERE dedupe_key IS NOT NULL AND status IN ('queued', 'running')")

    op.create_table("schedules",
                    sa.Column("id", sa.String(64), primary_key=True),
                    sa.Column("kind", sa.String(40), nullable=False),
                    sa.Column("name", sa.String(200), nullable=False),
                    sa.Column("payload", sa.JSON, nullable=False),
                    sa.Column("start_local", sa.String(19), nullable=False),
                    sa.Column("timezone", sa.String(64), nullable=False),
                    sa.Column("rrule", sa.String(500), nullable=True),
                    sa.Column("enabled", sa.Boolean, nullable=False),
                    sa.Column("system", sa.Boolean, nullable=False),
                    sa.Column("checked_until", TS, nullable=False),
                    sa.Column("created_at", TS, nullable=False),
                    sa.Column("updated_at", TS, nullable=False))

    op.create_table("uploads",
                    sa.Column("id", sa.String(64), primary_key=True),
                    sa.Column("workspace", sa.String(40), nullable=False),
                    sa.Column("folder", sa.Text, nullable=False),
                    sa.Column("filename", sa.String(200), nullable=False),
                    sa.Column("size", sa.Integer, nullable=False),
                    sa.Column("sha256", sa.String(64), nullable=True),
                    sa.Column("received", sa.Integer, nullable=False),
                    sa.Column("status", sa.String(16), nullable=False),
                    sa.Column("detail", sa.Text, server_default=""),
                    sa.Column("stored_path", sa.Text, nullable=True),
                    sa.Column("job_id", sa.Integer, nullable=True),
                    sa.Column("created_at", TS, nullable=False),
                    sa.Column("updated_at", TS, nullable=False, index=True))

    op.create_table("data_versions",
                    sa.Column("kind", sa.String(32), primary_key=True),
                    sa.Column("version", sa.Integer, nullable=False))
    for table in COUNTED:
        op.execute(f"INSERT INTO data_versions (kind, version) VALUES ('{table}', 0)")
        for action in ("INSERT", "UPDATE", "DELETE"):
            op.execute(f"CREATE TRIGGER bump_{table}_{action.lower()} AFTER {action} ON {table} BEGIN "
                       f"UPDATE data_versions SET version = version + 1 WHERE kind = '{table}'; END")


def downgrade() -> None:
    for table in COUNTED:
        for action in ("insert", "update", "delete"):
            op.execute(f"DROP TRIGGER IF EXISTS bump_{table}_{action}")
    op.drop_table("data_versions")
    op.drop_table("uploads")
    op.drop_table("schedules")
    op.execute("DROP INDEX IF EXISTS ux_jobs_active_dedupe")
    op.drop_index("ix_jobs_next", "jobs")
    op.drop_table("jobs")
