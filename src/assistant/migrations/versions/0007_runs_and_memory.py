"""Multi-step runs, meetings and commitments; long-term memory with sources and confidence.

Revision ID: 0007_runs_and_memory
Revises: 0006_knowledge
Create Date: 2026-12-17

The steps of a run (its LangGraph checkpoints) live in a separate file,
<data_dir>/runs/checkpoints.sqlite, managed by LangGraph itself. These tables
hold what the app needs to list, compare and explain runs and memories.
"""
import sqlalchemy as sa
from alembic import op

revision = "0007_runs_and_memory"
down_revision = "0006_knowledge"
branch_labels = None
depends_on = None

TS = sa.String(32)
MEMORY_COLUMNS = [
    sa.Column("key", sa.String(200), nullable=False, server_default=""),      # e.g. "home_city": same key = same question
    sa.Column("kind", sa.String(16), nullable=False, server_default="fact"),   # fact / preference / instruction
    sa.Column("status", sa.String(16), nullable=False, server_default="active"),
    sa.Column("evidence", sa.JSON, nullable=False, server_default=sa.text("'[]'")),
    sa.Column("last_confirmed_at", TS, nullable=True),
    sa.Column("expires_at", TS, nullable=True),
    sa.Column("checked_at", TS, nullable=True),
    sa.Column("superseded_by", sa.String(64), nullable=True),
]


def upgrade() -> None:
    for column in MEMORY_COLUMNS:
        op.add_column("memories", column)
    op.create_table(
        "memory_blocklist",                              # "never keep this": not learned again
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("key", sa.String(200), nullable=False, server_default=""),
        sa.Column("content_norm", sa.Text, nullable=False),
        sa.Column("created_at", TS, nullable=False),
    )
    op.create_table(
        "memory_progress",                               # how far each conversation has been learned from
        sa.Column("conversation_id", sa.String(64), primary_key=True),
        sa.Column("learned_upto", TS, nullable=False),
    )
    op.create_table(
        "runs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("kind", sa.String(32), nullable=False, index=True),          # meeting / presentation / email
        sa.Column("title", sa.Text, nullable=False, server_default=""),
        sa.Column("status", sa.String(16), nullable=False, index=True),
        sa.Column("input", sa.JSON, nullable=False),
        sa.Column("input_hash", sa.String(64), nullable=False, index=True),
        sa.Column("options", sa.JSON, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("thread_id", sa.String(64), nullable=False, index=True),     # LangGraph thread (shared by replays)
        sa.Column("parent_run_id", sa.String(64), nullable=True),
        sa.Column("fork_checkpoint_id", sa.String(64), nullable=True),          # replayed / branched from here
        sa.Column("head_checkpoint_id", sa.String(64), nullable=True),          # this run's latest step
        sa.Column("result", sa.JSON, nullable=True),
        sa.Column("error", sa.Text, nullable=False, server_default=""),
        sa.Column("error_kind", sa.String(16), nullable=True),                  # temporary / permanent
        sa.Column("job_id", sa.Integer, nullable=True),
        sa.Column("cost_usd", sa.Float, nullable=False, server_default="0"),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("started_at", TS, nullable=True),
        sa.Column("finished_at", TS, nullable=True),
    )
    op.create_table(
        "meetings",
        sa.Column("id", sa.String(64), primary_key=True),                       # hash of the transcript
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("held_on", sa.String(10), nullable=True),                     # YYYY-MM-DD
        sa.Column("run_id", sa.String(64), nullable=True),
        sa.Column("summary", sa.Text, nullable=False, server_default=""),
        sa.Column("topics", sa.JSON, nullable=False, server_default=sa.text("'[]'")),
        sa.Column("people", sa.JSON, nullable=False, server_default=sa.text("'[]'")),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
    )
    op.create_table(
        "commitments",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("meeting_id", sa.String(64), sa.ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False,
                  index=True),
        sa.Column("owner", sa.Text, nullable=False),                            # a person, or "unclear"
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("due", TS, nullable=True),
        sa.Column("due_text", sa.Text, nullable=False, server_default=""),
        sa.Column("status", sa.String(16), nullable=False, server_default="open", index=True),  # open/done/dropped
        sa.Column("task_id", sa.String(64), nullable=True),
        sa.Column("sources", sa.JSON, nullable=False, server_default=sa.text("'[]'")),   # who said it, where
        sa.Column("changes", sa.JSON, nullable=False, server_default=sa.text("'[]'")),   # owner changes, mentions
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("closed_at", TS, nullable=True),
        sa.Column("closed_by", sa.Text, nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_table("commitments")
    op.drop_table("meetings")
    op.drop_table("runs")
    op.drop_table("memory_progress")
    op.drop_table("memory_blocklist")
    with op.batch_alter_table("memories") as batch:
        for column in MEMORY_COLUMNS:
            batch.drop_column(column.name)
