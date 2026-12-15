"""How long data is kept. RULES is the plain-language version shown to the user.

preview() shows what WOULD be removed (optionally "within the next N days");
apply() removes exactly that, inside one transaction. Nothing the user wrote
(notes, events, projects, workflows, memories) is ever removed automatically:
only trash, finished work, idle chats, old history and old activity records.
"""
import shutil
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import delete, func, select

from assistant.domain import utc_now
from assistant.models import (HistoryRow, HookDeliveryRow, IdempotencyRow, JobRow, LlmCallRow, MessageRow,
                              UploadRow)
from assistant.observability import obs
from assistant.repository import NotFoundError

RULES = [
    "Things you delete go to the trash. After {trash_days} days in the trash they are removed for good.",
    "Finished tasks are removed {retention_days} days after they were last changed.",
    "Conversations with no new messages for {retention_days} days are removed, with their messages.",
    "Older versions of a record are kept for {retention_days} days; the latest version is always kept.",
    "Activity records (the runs folder) are kept for {runs_keep_days} days.",
    "Notes, events, projects, workflows and memories are never removed automatically.",
    "Before each database upgrade a backup is made; the newest 5 backups are kept.",
    "Answers kept for safely retrying API writes are kept for 1 day.",
    "The record of what local scripts (hooks) were told is kept for {runs_keep_days} days.",
    "Finished background jobs (done, gave up, cancelled, dropped) are listed for {runs_keep_days} days.",
    "Uploads that were never finished are thrown away after 1 day.",
    "The record of model calls (text sent and received, tokens, cost) is kept for {retention_days} days.",
]
IDEMPOTENCY_KEEP = timedelta(days=1)
UNFINISHED_UPLOAD_KEEP = timedelta(days=1)


def explain_rules(settings) -> list[str]:
    values = {"trash_days": settings.trash_days, "retention_days": settings.retention_days,
              "runs_keep_days": settings.runs_keep_days}
    return [rule.format(**values) for rule in RULES]


@dataclass(frozen=True)
class Expiring:
    kind: str
    id: str
    label: str
    reason: str


@dataclass
class RetentionReport:
    records: list[Expiring] = field(default_factory=list)
    old_versions: int = 0
    run_folders: list[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not (self.records or self.old_versions or self.run_folders)


def _label(record) -> str:
    for name in ("title", "name", "content"):
        value = getattr(record, name, None)
        if value:
            return value[:60]
    return record.id


def preview(store, settings, now: datetime | None = None, days_ahead: int = 0) -> RetentionReport:
    """What will be removed by `now + days_ahead` (days_ahead=7: 'expiring this week')."""
    when = (now or utc_now()) + timedelta(days=days_ahead)
    trash_cutoff = when - timedelta(days=settings.trash_days)
    keep_cutoff = when - timedelta(days=settings.retention_days)
    report = RetentionReport()
    seen = set()

    def add(kind, record, reason):
        if (kind, record.id) not in seen:
            seen.add((kind, record.id))
            report.records.append(Expiring(kind, record.id, _label(record), reason))

    for kind in store.KINDS:
        for record in store.repo(kind).list(only_deleted=True, limit=None):
            if record.deleted_at < trash_cutoff:
                add(kind, record, f"in the trash since {record.deleted_at:%Y-%m-%d}")

    for task in store.tasks.list(limit=None, status="done"):
        if task.updated_at < keep_cutoff:
            add("tasks", task, f"finished, unchanged since {task.updated_at:%Y-%m-%d}")

    for conversation in store.conversations.list(limit=None):
        newest = store.session.scalar(select(func.max(MessageRow.created_at)).where(
            MessageRow.conversation_id == conversation.id))
        last_activity = max(conversation.updated_at, newest or conversation.updated_at)
        if last_activity < keep_cutoff:
            add("conversations", conversation, f"no activity since {last_activity:%Y-%m-%d}")

    report.old_versions = store.session.scalar(select(func.count()).select_from(_old_history(keep_cutoff)))
    report.run_folders = [p.name for p in _old_run_folders(settings.runs_dir, when.date(), settings.runs_keep_days)]
    return report


def apply(store, settings, now: datetime | None = None) -> RetentionReport:
    """Remove everything preview() lists for `now`."""
    now = now or utc_now()
    report = preview(store, settings, now)
    with obs.step("retention.apply", records=len(report.records), old_versions=report.old_versions,
                  run_folders=len(report.run_folders)):
        for item in report.records:
            try:
                store.repo(item.kind).purge(item.id, actor="retention")
            except NotFoundError:
                pass  # already removed together with its parent (e.g. a message of a purged chat)
        keep_cutoff = now - timedelta(days=settings.retention_days)
        store.session.execute(delete(HistoryRow).where(HistoryRow.id.in_(select(_old_history(keep_cutoff).c.id))))
        for name in report.run_folders:
            shutil.rmtree(settings.runs_dir / name, ignore_errors=True)
        store.session.execute(delete(IdempotencyRow).where(IdempotencyRow.created_at < now - IDEMPOTENCY_KEEP))
        activity_cutoff = now - timedelta(days=settings.runs_keep_days)
        store.session.execute(delete(HookDeliveryRow).where(HookDeliveryRow.at < activity_cutoff))
        store.session.execute(delete(JobRow).where(JobRow.status.in_(("done", "dead", "cancelled", "dropped")),
                                                   JobRow.finished_at < activity_cutoff))
        stale = store.session.scalars(select(UploadRow).where(
            UploadRow.status == "receiving", UploadRow.updated_at < now - UNFINISHED_UPLOAD_KEEP)).all()
        for upload in stale:
            (settings.uploads_dir / f"{upload.id}.part").unlink(missing_ok=True)
            store.session.delete(upload)
        store.session.execute(delete(UploadRow).where(UploadRow.status != "receiving",
                                                      UploadRow.updated_at < activity_cutoff))
        store.session.execute(delete(LlmCallRow).where(LlmCallRow.at < keep_cutoff))
    return report


def _old_history(cutoff: datetime):
    """History lines older than cutoff, except the newest line of each record."""
    newest = select(func.max(HistoryRow.id)).group_by(HistoryRow.kind, HistoryRow.entity_id)
    return select(HistoryRow.id).where(HistoryRow.at < cutoff, HistoryRow.id.not_in(newest)).subquery()


def _old_run_folders(runs_dir, today: date, keep_days: int):
    if not runs_dir.exists():
        return []
    cutoff = today - timedelta(days=keep_days)
    old = []
    for folder in sorted(runs_dir.iterdir()):
        try:
            if folder.is_dir() and date.fromisoformat(folder.name) < cutoff:
                old.append(folder)
        except ValueError:
            continue  # not a date folder: not ours to delete
    return old
