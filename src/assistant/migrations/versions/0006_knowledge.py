"""The knowledge store: indexed folders, their documents, passages, tables and conflicts.

Revision ID: 0006_knowledge
Revises: 0005_llm_gateway
Create Date: 2026-12-17

SQLite holds the truth: every passage's text, where it came from, and a
keyword index (FTS5). The vectors live in Chroma (<data_dir>/knowledge/chroma)
and can always be rebuilt from these tables, so a damaged vector store is
never a loss of data.
"""
import sqlalchemy as sa
from alembic import op

revision = "0006_knowledge"
down_revision = "0005_llm_gateway"
branch_labels = None
depends_on = None

TS = sa.String(32)


def upgrade() -> None:
    op.create_table(
        "kb_sources",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("workspace", sa.String(40), nullable=False),
        sa.Column("path", sa.Text, nullable=False, server_default=""),      # folder inside the workspace
        sa.Column("root", sa.Text, nullable=False),                          # the workspace folder when added
        sa.Column("exclude", sa.JSON, nullable=False, server_default=sa.text("'[]'")),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("last_indexed_at", TS, nullable=True),
        sa.Column("last_result", sa.JSON, nullable=True),
    )
    op.create_table(
        "kb_documents",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("source_id", sa.String(64), sa.ForeignKey("kb_sources.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("workspace", sa.String(40), nullable=False),
        sa.Column("path", sa.Text, nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("title", sa.Text, nullable=False, server_default=""),
        sa.Column("size", sa.Integer, nullable=False, server_default="0"),
        sa.Column("mtime_ns", sa.Integer, nullable=False, server_default="0"),
        sa.Column("sha256", sa.String(64), nullable=True, index=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("detail", sa.Text, nullable=False, server_default=""),
        sa.Column("chunks", sa.Integer, nullable=False, server_default="0"),
        sa.Column("chunking", sa.String(40), nullable=False, server_default=""),
        sa.Column("fingerprint", sa.JSON, nullable=False, server_default=sa.text("'[]'")),
        sa.Column("version_group", sa.String(64), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("indexed_at", TS, nullable=True),
        sa.UniqueConstraint("workspace", "path", name="ux_kb_documents_path"),
    )
    op.create_table(
        "kb_chunks",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("document_id", sa.String(64), sa.ForeignKey("kb_documents.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("ordinal", sa.Integer, nullable=False),
        sa.Column("location", sa.Text, nullable=False, server_default=""),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("text_hash", sa.String(64), nullable=False),
    )
    op.execute("CREATE VIRTUAL TABLE kb_chunks_fts USING fts5(chunk_id UNINDEXED, title, location, text, "
               "tokenize='porter unicode61 remove_diacritics 2')")
    op.create_table(
        "kb_tables",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("document_id", sa.String(64), sa.ForeignKey("kb_documents.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("columns", sa.JSON, nullable=False),
        sa.Column("rows", sa.JSON, nullable=False),
        sa.Column("blank_rows", sa.Integer, nullable=False, server_default="0"),
        sa.Column("notes", sa.JSON, nullable=False, server_default=sa.text("'[]'")),
    )
    op.create_table(
        "kb_conflicts",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("kind", sa.String(16), nullable=False),             # contradiction / versions
        sa.Column("doc_a", sa.String(64), nullable=False),
        sa.Column("doc_b", sa.String(64), nullable=False),
        sa.Column("topic", sa.Text, nullable=False, server_default=""),
        sa.Column("claim_a", sa.Text, nullable=False, server_default=""),
        sa.Column("claim_b", sa.Text, nullable=False, server_default=""),
        sa.Column("status", sa.String(16), nullable=False, server_default="open"),
        sa.Column("detected_at", TS, nullable=False),
        sa.Column("detail", sa.Text, nullable=False, server_default=""),
    )
    op.create_table(
        "kb_embed_cache",
        sa.Column("text_hash", sa.String(64), primary_key=True),
        sa.Column("embedder", sa.String(40), primary_key=True),
        sa.Column("vector", sa.LargeBinary, nullable=False),
    )
    # The retrieval cache (cache.py) must notice any change to the knowledge store.
    op.execute("INSERT INTO data_versions (kind, version) VALUES ('knowledge', 0)")
    for table in ("kb_chunks", "kb_documents"):
        for action in ("INSERT", "UPDATE", "DELETE"):
            op.execute(f"CREATE TRIGGER bump_{table}_{action.lower()} AFTER {action} ON {table} BEGIN "
                       "UPDATE data_versions SET version = version + 1 WHERE kind = 'knowledge'; END")


def downgrade() -> None:
    for table in ("kb_chunks", "kb_documents"):
        for action in ("insert", "update", "delete"):
            op.execute(f"DROP TRIGGER IF EXISTS bump_{table}_{action}")
    op.execute("DELETE FROM data_versions WHERE kind = 'knowledge'")
    op.drop_table("kb_embed_cache")
    op.drop_table("kb_conflicts")
    op.drop_table("kb_tables")
    op.execute("DROP TABLE IF EXISTS kb_chunks_fts")
    op.drop_table("kb_chunks")
    op.drop_table("kb_documents")
    op.drop_table("kb_sources")
