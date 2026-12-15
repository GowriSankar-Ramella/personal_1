"""Model catalog, a record of every model call, and conversation fields for the assistants.

Revision ID: 0005_llm_gateway
Revises: 0004_jobs_schedules_uploads
Create Date: 2026-12-16

Existing conversations and messages keep working: the new columns have
defaults ("general", "", NULL, {}).

Prices are US$ per million tokens, Anthropic's list prices on 2026-11-03.
They are data, not code: PATCH /api/v2/llm/models/{id} changes them.
"""
import sqlalchemy as sa
from alembic import op

revision = "0005_llm_gateway"
down_revision = "0004_jobs_schedules_uploads"
branch_labels = None
depends_on = None

TS = sa.String(32)
SEEDED_AT = "2026-12-16T00:00:00.000000+00:00"

SEED_MODELS = [
    # id, label, input $/Mtok, output $/Mtok, tier
    ("claude-opus-5-5", "Claude Opus 5.5", 4.00, 20.00, 3),
    ("claude-sonnet-5-5", "Claude Sonnet 5.5", 2.00, 10.00, 2),
    ("claude-haiku-5-5", "Claude Haiku 5.5", 0.10, 0.50, 1),
]


def upgrade() -> None:
    models = op.create_table(
        "llm_models",
        sa.Column("id", sa.String(100), primary_key=True),
        sa.Column("provider", sa.String(40), nullable=False),
        sa.Column("label", sa.String(200), nullable=False, server_default=""),
        sa.Column("input_per_mtok", sa.Float, nullable=False),
        sa.Column("output_per_mtok", sa.Float, nullable=False),
        sa.Column("tier", sa.Integer, nullable=False, server_default="2"),
        sa.Column("context_window", sa.Integer, nullable=False, server_default="200000"),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
    )
    op.bulk_insert(models, [
        {"id": mid, "provider": "anthropic", "label": label, "input_per_mtok": inp, "output_per_mtok": out,
         "tier": tier, "context_window": 1_000_000, "enabled": True,
         "created_at": SEEDED_AT, "updated_at": SEEDED_AT}
        for mid, label, inp, out, tier in SEED_MODELS
    ])

    op.create_table(
        "llm_calls",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("at", TS, nullable=False, index=True),
        sa.Column("request_id", sa.String(32), nullable=False, index=True),
        sa.Column("attempt", sa.Integer, nullable=False),
        sa.Column("assistant", sa.String(40), nullable=False),
        sa.Column("conversation_id", sa.String(64), nullable=True, index=True),
        sa.Column("provider", sa.String(40), nullable=False),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("reason", sa.Text, nullable=False, server_default=""),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error_kind", sa.String(32), nullable=True),
        sa.Column("error", sa.Text, nullable=False, server_default=""),
        sa.Column("input_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("estimated", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("cost_usd", sa.Float, nullable=False, server_default="0"),
        sa.Column("duration_ms", sa.Float, nullable=False, server_default="0"),
        sa.Column("prompt_version", sa.String(32), nullable=False, server_default=""),
        sa.Column("run_id", sa.String(32), nullable=True),
        sa.Column("input_text", sa.Text, nullable=False, server_default=""),
        sa.Column("output_text", sa.Text, nullable=False, server_default=""),
        sa.Column("meta", sa.JSON, nullable=False, server_default=sa.text("'{}'")),
    )

    with op.batch_alter_table("conversations") as batch:
        batch.add_column(sa.Column("assistant", sa.String(40), nullable=False, server_default="general"))
        batch.add_column(sa.Column("summary", sa.Text, nullable=False, server_default=""))
        batch.add_column(sa.Column("summary_upto", TS, nullable=True))
    with op.batch_alter_table("messages") as batch:
        batch.add_column(sa.Column("meta", sa.JSON, nullable=False, server_default=sa.text("'{}'")))


def downgrade() -> None:
    with op.batch_alter_table("messages") as batch:
        batch.drop_column("meta")
    with op.batch_alter_table("conversations") as batch:
        batch.drop_column("summary_upto")
        batch.drop_column("summary")
        batch.drop_column("assistant")
    op.drop_table("llm_calls")
    op.drop_table("llm_models")
