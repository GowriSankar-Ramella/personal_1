"""Database tables (SQLAlchemy ORM). Only the data layer imports this file.

The rest of the app works with the pydantic records in domain.py; the
repositories in repository.py translate between the two.

Relationship rules (enforced by foreign keys here, and by the repositories
for soft deletes; see docs/M2-design.md):
  project  -> tasks          deleted with the project (CASCADE)
  project  -> notes, events  kept; only the link is cleared (SET NULL)
  conversation -> messages   deleted with the conversation (CASCADE)
"""
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Index, Integer, LargeBinary, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator):
    """Store aware datetimes as fixed-width UTC text, read them back as aware.

    SQLite has no real datetime type; SQLAlchemy's default silently DROPS the
    time zone. This stores '2026-03-06T18:00:00.000000+00:00', which also
    sorts correctly as text, so "older than" queries work.
    """
    impl = String(32)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("refusing to store a datetime without a time zone")
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds")

    def process_result_value(self, value: str | None, dialect):
        return None if value is None else datetime.fromisoformat(value)


class Base(DeclarativeBase):
    pass


class RecordColumns:
    """Columns every record table has (matches domain.Record)."""
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, index=True)
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True, index=True)
    deleted_with: Mapped[str | None] = mapped_column(String(100), nullable=True)  # "projects/<id>"


class ProjectRow(RecordColumns, Base):
    __tablename__ = "projects"
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")


class TaskRow(RecordColumns, Base):
    __tablename__ = "tasks"
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    due: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    project_id: Mapped[str | None] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True)


class NoteRow(RecordColumns, Base):
    __tablename__ = "notes"
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    body: Mapped[str] = mapped_column(Text, default="")
    tags: Mapped[list] = mapped_column(JSON, default=list)
    project_id: Mapped[str | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)


class EventRow(RecordColumns, Base):
    __tablename__ = "events"
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    start: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, index=True)
    end: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    location: Mapped[str] = mapped_column(Text, default="")
    all_day: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)  # added in 0002
    rrule: Mapped[str | None] = mapped_column(String(500), nullable=True)            # added in 0003
    overrides: Mapped[list] = mapped_column(JSON, nullable=False, default=list)      # added in 0003
    project_id: Mapped[str | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)


class ConversationRow(RecordColumns, Base):
    __tablename__ = "conversations"
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    assistant: Mapped[str] = mapped_column(String(40), nullable=False, default="general")   # added in 0005
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")                  # added in 0005
    summary_upto: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)       # added in 0005


class MessageRow(RecordColumns, Base):
    __tablename__ = "messages"
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    meta: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)                  # added in 0005


class WorkflowRow(RecordColumns, Base):
    __tablename__ = "workflows"
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    definition: Mapped[dict] = mapped_column(JSON, default=dict)


class MemoryRow(RecordColumns, Base):
    __tablename__ = "memories"
    content: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, default="")
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    key: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="fact")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    evidence: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    last_confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    superseded_by: Mapped[str | None] = mapped_column(String(64), nullable=True)


class HistoryRow(Base):
    """One line per change to any record: who, when, what changed, and a full copy."""
    __tablename__ = "record_history"
    __table_args__ = (Index("ix_history_entity", "kind", "entity_id", "version"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)  # create/update/delete/undelete/restore
    changed_fields: Mapped[list] = mapped_column(JSON, default=list)
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)       # the record after this change
    actor: Mapped[str] = mapped_column(String(64), nullable=False)    # "user", "seed-import", a job name...
    at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, index=True)


class IdempotencyRow(Base):
    """Remembers the answer to a write request, so a retried request is not done twice."""
    __tablename__ = "idempotency_keys"
    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)   # hash of method+path+body
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    response: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, index=True)


class HookDeliveryRow(Base):
    """What each local script was told, and how it went."""
    __tablename__ = "hook_deliveries"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hook: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    event: Mapped[str] = mapped_column(String(50), nullable=False)
    record_id: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)      # ok / failed / timeout / error
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    detail: Mapped[str] = mapped_column(Text, default="")
    at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, index=True)


class JobRow(Base):
    """One piece of background work. The queue lives here, so it survives restarts.

    status: queued -> running -> done
                              -> queued again (retry later, see `reason`)
                              -> dead       (gave up; the user can retry it)
                              -> cancelled
            dropped: never ran (missed while the app was off, see `reason`)
    """
    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_next", "status", "priority", "run_at"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)   # also the order of arrival
    kind: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=5)        # higher runs first
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    run_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)             # not before this time
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    reason: Mapped[str] = mapped_column(Text, default="")             # why it waits / was dropped / died
    last_error: Mapped[str] = mapped_column(Text, default="")
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    dedupe_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    schedule_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)  # running: alive until
    run_id: Mapped[str | None] = mapped_column(String(32), nullable=True)            # observability run
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True, index=True)


class ScheduleRow(Base):
    """A one-off or repeating job: reminders, the daily briefing, housekeeping."""
    __tablename__ = "schedules"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    start_local: Mapped[str] = mapped_column(String(19), nullable=False)   # wall clock, "2026-12-21T07:00:00"
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)      # a zone name, or "local"
    rrule: Mapped[str | None] = mapped_column(String(500), nullable=True)  # None = one-off
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    system: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)   # created by the app
    checked_until: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)   # fired everything up to here
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class UploadRow(Base):
    """A file arriving in pieces. Can be resumed from `received` after an interruption."""
    __tablename__ = "uploads"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    workspace: Mapped[str] = mapped_column(String(40), nullable=False)
    folder: Mapped[str] = mapped_column(Text, nullable=False, default="")    # relative to the workspace
    filename: Mapped[str] = mapped_column(String(200), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    received: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(16), nullable=False)          # receiving/checking/stored/rejected/aborted
    detail: Mapped[str] = mapped_column(Text, default="")
    stored_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, index=True)


class DataVersionRow(Base):
    """A counter per table, raised by database triggers on every change (see cache.py)."""
    __tablename__ = "data_versions"
    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


# Note: the full-text index ("search_index", an FTS5 virtual table) is created
# in migration 0001 with raw SQL, because SQLAlchemy has no FTS5 table type.


class LlmModelRow(Base):
    """The model catalog: what can be used, from which provider, at what price."""
    __tablename__ = "llm_models"
    id: Mapped[str] = mapped_column(String(100), primary_key=True)          # the provider's model id
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    label: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    input_per_mtok: Mapped[float] = mapped_column(Float, nullable=False)     # US$ per million input tokens
    output_per_mtok: Mapped[float] = mapped_column(Float, nullable=False)    # US$ per million output tokens
    tier: Mapped[int] = mapped_column(Integer, nullable=False, default=2)    # 1 small, 2 medium, 3 large
    context_window: Mapped[int] = mapped_column(Integer, nullable=False, default=200_000)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class LlmCallRow(Base):
    """One attempt to call a model: what went in, what came out, tokens, cost, and why this model.

    A request that needed a retry or a fallback has several rows with the same request_id.
    """
    __tablename__ = "llm_calls"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, index=True)
    request_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False)            # 1, 2, ... within the request
    assistant: Mapped[str] = mapped_column(String(40), nullable=False)       # or "summarizer", "eval"
    conversation_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")    # why this model was used
    status: Mapped[str] = mapped_column(String(16), nullable=False)          # ok / error / stopped
    error_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    estimated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)   # tokens guessed (stopped stream)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    duration_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    run_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    input_text: Mapped[str] = mapped_column(Text, nullable=False, default="")     # redacted
    output_text: Mapped[str] = mapped_column(Text, nullable=False, default="")    # redacted
    meta: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)        # what the context was made of


# ---- knowledge (M6); see migration 0006 and assistant/knowledge/ ------------------

class KbSourceRow(Base):
    """A folder the user asked to index: (workspace, path inside it)."""
    __tablename__ = "kb_sources"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    workspace: Mapped[str] = mapped_column(String(40), nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False, default="")
    root: Mapped[str] = mapped_column(Text, nullable=False)        # the workspace folder when it was added
    exclude: Mapped[list] = mapped_column(JSON, nullable=False, default=list)   # glob patterns, e.g. "old/*"
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    last_indexed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_result: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class KbDocumentRow(Base):
    """One file of an indexed folder, and what became of it.

    status: indexed | needs_ocr (no text layer) | skipped (type/size) | failed | changing
    """
    __tablename__ = "kb_documents"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_id: Mapped[str] = mapped_column(ForeignKey("kb_sources.id", ondelete="CASCADE"), nullable=False,
                                           index=True)
    workspace: Mapped[str] = mapped_column(String(40), nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False)           # relative to the workspace
    kind: Mapped[str] = mapped_column(String(16), nullable=False)     # text/markdown/pdf/docx/csv/xlsx/other
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mtime_ns: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    chunks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    chunking: Mapped[str] = mapped_column(String(40), nullable=False, default="")   # "1000/150": redo if changed
    fingerprint: Mapped[list] = mapped_column(JSON, nullable=False, default=list)   # for spotting versions
    version_group: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    indexed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class KbChunkRow(Base):
    """One passage. Its text is kept here; Chroma keeps only its vector (rebuildable)."""
    __tablename__ = "kb_chunks"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("kb_documents.id", ondelete="CASCADE"), nullable=False,
                                             index=True)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    location: Mapped[str] = mapped_column(Text, nullable=False, default="")   # "page 3", "## Methods", "rows 2-21"
    text: Mapped[str] = mapped_column(Text, nullable=False)
    text_hash: Mapped[str] = mapped_column(String(64), nullable=False)


class KbTableRow(Base):
    """A table from a spreadsheet or CSV, kept whole for the tables assistant."""
    __tablename__ = "kb_tables"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("kb_documents.id", ondelete="CASCADE"), nullable=False,
                                             index=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)                  # sheet name or file name
    columns: Mapped[list] = mapped_column(JSON, nullable=False)
    rows: Mapped[list] = mapped_column(JSON, nullable=False)
    blank_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    notes: Mapped[list] = mapped_column(JSON, nullable=False, default=list)  # e.g. "column 'Date' holds numbers"


class KbConflictRow(Base):
    """Two documents that disagree (or are versions of one another). Shown, never silently resolved."""
    __tablename__ = "kb_conflicts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)           # contradiction / versions
    doc_a: Mapped[str] = mapped_column(String(64), nullable=False)
    doc_b: Mapped[str] = mapped_column(String(64), nullable=False)
    topic: Mapped[str] = mapped_column(Text, nullable=False, default="")
    claim_a: Mapped[str] = mapped_column(Text, nullable=False, default="")
    claim_b: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")   # open / dismissed
    detected_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")


class KbEmbedCacheRow(Base):
    """Vectors by text, so unchanged or repeated passages are never embedded twice."""
    __tablename__ = "kb_embed_cache"
    text_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    embedder: Mapped[str] = mapped_column(String(40), primary_key=True)
    vector: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


# ---- M7: runs, meetings, commitments, memory housekeeping -----------------------------

class MemoryBlockRow(Base):
    """Something the user asked never to keep: it is not learned again."""
    __tablename__ = "memory_blocklist"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    content_norm: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class MemoryProgressRow(Base):
    __tablename__ = "memory_progress"
    conversation_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    learned_upto: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class RunRow(Base):
    """One multi-step run (meeting / presentation / email). Its steps are LangGraph checkpoints."""
    __tablename__ = "runs"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    input: Mapped[dict] = mapped_column(JSON, nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    options: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    thread_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    parent_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fork_checkpoint_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    head_checkpoint_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    error_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class MeetingRow(Base):
    __tablename__ = "meetings"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    held_on: Mapped[str | None] = mapped_column(String(10), nullable=True)
    run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    topics: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    people: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class CommitmentRow(Base):
    """A promise made in a meeting, followed until it is closed."""
    __tablename__ = "commitments"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    meeting_id: Mapped[str] = mapped_column(ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False, index=True)
    owner: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    due: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    due_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open", index=True)
    task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sources: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    changes: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    closed_by: Mapped[str] = mapped_column(Text, nullable=False, default="")
