"""Initial structure: records, change history and the full-text index.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-16

Migrations describe tables with plain column types (String for datetimes)
instead of importing models.py, so this file keeps working after the models
change in later releases.
"""
import sqlalchemy as sa
from alembic import op

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None

TS = sa.String(32)  # UTC timestamps stored as fixed-width text (see models.UTCDateTime)


def record_columns():
    return [
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False, index=True),
        sa.Column("deleted_at", TS, nullable=True, index=True),
        sa.Column("deleted_with", sa.String(100), nullable=True),
    ]


def upgrade() -> None:
    op.create_table("projects", *record_columns(),
                    sa.Column("name", sa.String(200), nullable=False),
                    sa.Column("description", sa.Text, server_default=""))
    op.create_table("tasks", *record_columns(),
                    sa.Column("title", sa.String(500), nullable=False),
                    sa.Column("status", sa.String(16), nullable=False, server_default="open"),
                    sa.Column("due", TS, nullable=True),
                    sa.Column("notes", sa.Text, server_default=""),
                    sa.Column("project_id", sa.String(64),
                              sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True))
    op.create_table("notes", *record_columns(),
                    sa.Column("title", sa.String(500), nullable=False),
                    sa.Column("body", sa.Text, server_default=""),
                    sa.Column("tags", sa.JSON),
                    sa.Column("project_id", sa.String(64),
                              sa.ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True))
    op.create_table("events", *record_columns(),
                    sa.Column("title", sa.String(500), nullable=False),
                    sa.Column("start", TS, nullable=False, index=True),
                    sa.Column("end", TS, nullable=False),
                    sa.Column("timezone", sa.String(64), nullable=False),
                    sa.Column("location", sa.Text, server_default=""),
                    sa.Column("project_id", sa.String(64),
                              sa.ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True))
    op.create_table("conversations", *record_columns(),
                    sa.Column("title", sa.String(500), nullable=False))
    op.create_table("messages", *record_columns(),
                    sa.Column("conversation_id", sa.String(64),
                              sa.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True),
                    sa.Column("role", sa.String(16), nullable=False),
                    sa.Column("content", sa.Text, nullable=False))
    op.create_table("workflows", *record_columns(),
                    sa.Column("name", sa.String(200), nullable=False),
                    sa.Column("definition", sa.JSON))
    op.create_table("memories", *record_columns(),
                    sa.Column("content", sa.Text, nullable=False),
                    sa.Column("source", sa.Text, server_default=""),
                    sa.Column("confidence", sa.Float, nullable=False, server_default="1.0"))
    op.create_table("record_history",
                    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
                    sa.Column("kind", sa.String(32), nullable=False),
                    sa.Column("entity_id", sa.String(64), nullable=False),
                    sa.Column("version", sa.Integer, nullable=False),
                    sa.Column("action", sa.String(32), nullable=False),
                    sa.Column("changed_fields", sa.JSON),
                    sa.Column("snapshot", sa.JSON, nullable=False),
                    sa.Column("actor", sa.String(64), nullable=False),
                    sa.Column("at", TS, nullable=False, index=True))
    op.create_index("ix_history_entity", "record_history", ["kind", "entity_id", "version"])

    # Full-text index over notes, tasks, messages (and other records).
    # unicode61 + remove_diacritics: "cafe" finds "café"; works for any script.
    op.execute("""
        CREATE VIRTUAL TABLE search_index USING fts5(
            kind UNINDEXED, entity_id UNINDEXED, title, body,
            tokenize = 'unicode61 remove_diacritics 2')
    """)


def downgrade() -> None:
    op.execute("DROP TABLE search_index")
    op.drop_index("ix_history_entity", "record_history")
    for table in ("record_history", "memories", "workflows", "messages", "conversations",
                  "events", "notes", "tasks", "projects"):
        op.drop_table(table)
