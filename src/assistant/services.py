"""The service layer: the assistant's application rules, independent of HTTP.

The API (M3), background jobs (M4) and assistants (M5+) all call these same
methods, so a rule written here holds for every caller.

    ctx = AppContext(settings_manager, engine)
    with ctx.unit_of_work() as svc:          # one transaction
        task = svc.tasks.create("Send report")
        svc.tasks.update(task.id, {"status": "done"}, expected_version=task.version)
    # the same transaction queued hook deliveries for "task.created" and
    # "task.completed"; the background worker runs them after the commit.

AppContext also owns the M4 background machinery: the job queue, the
scheduler, the worker and its limiter, uploads, the progress feed and the cache;
and (M5) the model gateway and the chat service for the assistants; (M7) multi-step runs
and long-term memory.
"""
import hashlib
import os
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

from assistant.boundary import Boundary, OutsideBoundaryError
from assistant.domain import Event, EventOverride, Note, Task, TaskStatus
from assistant.cache import ResultCache
from assistant.feed import ProgressFeed
from assistant.hooks import Change, enqueue_hook_jobs
from assistant.jobs import KINDS, JobQueue
from assistant.limiter import WorkLimiter
from assistant.observability import obs
from assistant.recurrence import Occurrence, check_window, expand, find_clashes, is_occurrence
from assistant.repository import ConflictError, DataError, NotFoundError
from assistant.store import open_store


# ---- errors the API turns into status codes --------------------------------

class PreconditionRequired(DataError):
    """A change was sent without saying which version it is based on (If-Match)."""


class PreconditionFailed(DataError):
    """The caller's copy is out of date (or the file exists / does not exist)."""


class FileTooLargeError(DataError):
    pass


class NotTextFileError(DataError):
    pass


def _check_version(repo, record_id: str, expected_version: int):
    current = repo.get(record_id)
    if current.version != expected_version:
        raise ConflictError(repo.kind, record_id, {"*"}, current.version)
    return current


def _filters(**values) -> dict:
    return {k: v for k, v in values.items() if v is not None}


# ---- tasks -----------------------------------------------------------------

class TaskService:
    def __init__(self, store, changes: list[Change]):
        self.repo = store.tasks
        self.changes = changes

    def _emit(self, event: str, task: Task) -> None:
        self.changes.append(Change(event, task.model_dump(mode="json")))

    def create(self, title: str, due: datetime | None = None, notes: str = "",
               project_id: str | None = None, actor: str = "user") -> Task:
        task = self.repo.add(Task(title=title, due=due, notes=notes, project_id=project_id), actor)
        self._emit("task.created", task)
        return task

    def get(self, task_id: str) -> Task:
        return self.repo.get(task_id)

    def list(self, status: str | None = None, project_id: str | None = None,
             limit: int = 50, offset: int = 0) -> list[Task]:
        return self.repo.list(limit=limit, offset=offset, **_filters(status=status, project_id=project_id))

    def update(self, task_id: str, changes: dict, expected_version: int, actor: str = "user") -> Task:
        before = self.repo.get(task_id)
        after = self.repo.update(task_id, changes, expected_version, actor)
        if after.version != before.version:
            self._emit("task.updated", after)
            if before.status != after.status:
                self._emit("task.completed" if after.status is TaskStatus.DONE else "task.reopened", after)
        return after

    def delete(self, task_id: str, expected_version: int, actor: str = "user") -> Task:
        _check_version(self.repo, task_id, expected_version)
        task = self.repo.delete(task_id, actor)
        self._emit("task.deleted", task)
        return task

    def restore(self, task_id: str, actor: str = "user") -> Task:
        task = self.repo.undelete(task_id, actor)
        self._emit("task.restored", task)
        return task

    def history(self, task_id: str):
        return self.repo.history(task_id)


# ---- notes -----------------------------------------------------------------

class NoteService:
    def __init__(self, store):
        self.repo = store.notes

    def create(self, title: str, body: str = "", tags: list[str] | None = None,
               project_id: str | None = None, actor: str = "user") -> Note:
        return self.repo.add(Note(title=title, body=body, tags=tags or [], project_id=project_id), actor)

    def get(self, note_id: str) -> Note:
        return self.repo.get(note_id)

    def list(self, project_id: str | None = None, limit: int = 50, offset: int = 0) -> list[Note]:
        return self.repo.list(limit=limit, offset=offset, **_filters(project_id=project_id))

    def update(self, note_id: str, changes: dict, expected_version: int, actor: str = "user") -> Note:
        return self.repo.update(note_id, changes, expected_version, actor)

    def delete(self, note_id: str, expected_version: int, actor: str = "user") -> Note:
        _check_version(self.repo, note_id, expected_version)
        return self.repo.delete(note_id, actor)

    def restore(self, note_id: str, actor: str = "user") -> Note:
        return self.repo.undelete(note_id, actor)

    def history(self, note_id: str):
        return self.repo.history(note_id)

    def get_version(self, note_id: str, version: int) -> Note:
        return self.repo.get_version(note_id, version)

    def restore_version(self, note_id: str, version: int, expected_version: int, actor: str = "user") -> Note:
        return self.repo.restore_version(note_id, version, expected_version, actor)


# ---- calendar --------------------------------------------------------------

class CalendarService:
    # Changing any of these changes WHEN the occurrences are, so one-off changes are dropped.
    TIMING_FIELDS = {"start", "end", "timezone", "rrule"}

    def __init__(self, store, settings, changes: list[Change], cache: ResultCache | None = None):
        self.repo = store.events
        self.session = store.session
        self.settings = settings
        self.changes = changes
        self.cache = cache

    def _emit(self, event: str, record: Event) -> None:
        self.changes.append(Change(event, record.model_dump(mode="json")))

    def _clashes(self, event: Event) -> list[Occurrence]:
        return find_clashes(event, self.repo.list(limit=None))

    def create(self, title: str, start: datetime, end: datetime, timezone: str | None = None,
               location: str = "", all_day: bool = False, rrule: str | None = None,
               project_id: str | None = None, actor: str = "user") -> tuple[Event, list[Occurrence]]:
        event = Event(title=title, start=start, end=end, timezone=timezone or self.settings.timezone,
                      location=location, all_day=all_day, rrule=rrule, project_id=project_id)
        event = self.repo.add(event, actor)
        self._emit("event.created", event)
        return event, self._clashes(event)

    def get(self, event_id: str) -> Event:
        return self.repo.get(event_id)

    def update(self, event_id: str, changes: dict, expected_version: int,
               actor: str = "user") -> tuple[Event, list[Occurrence]]:
        current = self.repo.get(event_id)
        if self.TIMING_FIELDS & set(changes) and current.overrides:
            changes = changes | {"overrides": []}
        event = self.repo.update(event_id, changes, expected_version, actor)
        if event.version != current.version:
            self._emit("event.updated", event)
        return event, self._clashes(event)

    def delete(self, event_id: str, expected_version: int, actor: str = "user") -> Event:
        _check_version(self.repo, event_id, expected_version)
        event = self.repo.delete(event_id, actor)
        self._emit("event.deleted", event)
        return event

    def restore(self, event_id: str, actor: str = "user") -> Event:
        event = self.repo.undelete(event_id, actor)
        self._emit("event.restored", event)
        return event

    def occurrences(self, start: datetime, end: datetime) -> list[Occurrence]:
        """Everything on the calendar between start and end, repeats expanded.

        Cached until any event changes (cache.py). Not cached inside a unit of
        work that changed an event itself: that change is not committed yet.
        """
        check_window(start, end)

        def build():
            found = [o for event in self.repo.list(limit=None) for o in expand(event, start, end)]
            return sorted(found, key=lambda o: o.start)

        if self.cache is None or any(c.event.startswith("event.") for c in self.changes):
            return build()
        key = ("calendar", start.isoformat(), end.isoformat())
        return list(self.cache.get_or_build(self.session, key, {"events"}, build))

    def _change_occurrence(self, event_id: str, override: EventOverride, expected_version: int,
                           actor: str) -> Event:
        event = self.repo.get(event_id)
        if not event.rrule:
            raise DataError("only repeating events have occurrences to change; edit the event instead")
        if not is_occurrence(event, override.original_start):
            raise NotFoundError(f"event {event_id} has no occurrence starting at {override.original_start.isoformat()}")
        others = [o for o in event.overrides if o.original_start != override.original_start]
        updated = self.repo.update(event_id, {"overrides": others + [override]}, expected_version, actor)
        self._emit("event.updated", updated)
        return updated

    def cancel_occurrence(self, event_id: str, original_start: datetime, expected_version: int,
                          actor: str = "user") -> Event:
        return self._change_occurrence(event_id, EventOverride(original_start=original_start, cancelled=True),
                                       expected_version, actor)

    def move_occurrence(self, event_id: str, original_start: datetime, start: datetime, end: datetime,
                        expected_version: int, actor: str = "user") -> tuple[Event, list[Occurrence]]:
        override = EventOverride(original_start=original_start, start=start, end=end)
        event = self._change_occurrence(event_id, override, expected_version, actor)
        moved = Event(title=event.title, start=start, end=end, timezone=event.timezone, id=event.id)
        return event, self._clashes(moved)


# ---- files -----------------------------------------------------------------

@dataclass(frozen=True)
class FileContent:
    workspace: str
    path: str
    text: str
    etag: str
    size: int


_write_lock = threading.Lock()   # one file write at a time: keeps check-then-write safe


class FileService:
    """Files, always through the access boundary (see boundary.py)."""

    def __init__(self, settings):
        self.boundary = Boundary(settings.workspaces, settings.include_hidden_files)
        self.max_bytes = settings.max_file_bytes

    @staticmethod
    def etag(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()[:32]

    def workspaces(self) -> list[str]:
        return self.boundary.names()

    def list(self, workspace: str, path: str = ""):
        entries = self.boundary.list(workspace, path)
        obs.record("file.list", details={"workspace": workspace, "path": path, "entries": len(entries)})
        return entries

    def read(self, workspace: str, path: str) -> FileContent:
        real = self.boundary.resolve(workspace, path)
        if not real.is_file():
            raise NotFoundError(f"no file '{path}' in workspace '{workspace}'")
        if real.stat().st_size > self.max_bytes:
            raise FileTooLargeError(f"file is larger than {self.max_bytes} bytes")
        data = real.read_bytes()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise NotTextFileError("this is not a UTF-8 text file") from None
        obs.record("file.read", details={"workspace": workspace, "path": path, "bytes": len(data)})
        return FileContent(workspace, self.boundary.relative(workspace, real), text, self.etag(data), len(data))

    def write(self, workspace: str, path: str, text: str, if_match: str | None = None,
              create_only: bool = False) -> FileContent:
        """Create or replace a text file.

        Replacing needs the etag the caller read (if_match), so an out-of-date
        copy cannot overwrite newer content. create_only refuses to overwrite.
        """
        real = self.boundary.resolve(workspace, path)
        if not path or real.is_dir():
            raise DataError("give a file path, not a folder")
        data = text.encode("utf-8")
        if len(data) > self.max_bytes:
            raise FileTooLargeError(f"file is larger than {self.max_bytes} bytes")
        with _write_lock:
            if real.exists():
                if create_only:
                    raise PreconditionFailed("file already exists")
                if if_match is None:
                    raise PreconditionRequired("replacing a file needs If-Match with the etag you read")
                if self.etag(real.read_bytes()) != if_match:
                    raise PreconditionFailed("the file changed since you read it")
            elif if_match is not None:
                raise PreconditionFailed("the file does not exist (any more)")
            real.parent.mkdir(parents=True, exist_ok=True)
            temp = real.with_name(f".{real.name}.{uuid.uuid4().hex[:8]}.tmp")
            temp.write_bytes(data)
            os.replace(temp, real)                    # all or nothing, even if we crash
        obs.record("file.write", details={"workspace": workspace, "path": path, "bytes": len(data)})
        return FileContent(workspace, self.boundary.relative(workspace, real), text, self.etag(data), len(data))


# ---- putting it together ---------------------------------------------------

class Services:
    """Everything one unit of work can do. Created by AppContext.unit_of_work()."""

    def __init__(self, store, settings, changes: list[Change], cache: ResultCache | None = None):
        self.store = store
        self.changes = changes
        self.tasks = TaskService(store, changes)
        self.notes = NoteService(store)
        self.calendar = CalendarService(store, settings, changes, cache)
        self.files = FileService(settings)

    def search(self, query: str, kinds: list[str] | None = None, limit: int = 20):
        return self.store.search(query, kinds=kinds, limit=limit)

    def notify(self, event: str, record: dict) -> None:
        """Tell hooks about something that is not a record change (e.g. "reminder.due")."""
        self.changes.append(Change(event, record))


class AppContext:
    """The running application's shared parts: settings, database, queue, worker, feed, cache."""

    def __init__(self, settings_manager, engine, providers: dict | None = None):
        """providers: model providers by name; default = the real ones (tests pass fakes)."""
        from assistant import job_handlers  # noqa: F401  (registers the job kinds)
        from assistant.agents.chat import ChatService   # also registers conversation.summarize
        from assistant.knowledge import indexer  # noqa: F401  (registers the knowledge.* jobs)
        from assistant.knowledge.store import KnowledgeBase
        from assistant.memory import MemoryService       # also registers memory.learn / memory.maintain
        from assistant.runs import RunService             # also registers run.execute, commitments.review
        from assistant.llm.gateway import Gateway
        from assistant.scheduler import Scheduler
        from assistant.uploads import UploadService
        from assistant.worker import Worker

        self.settings_manager = settings_manager
        self.engine = engine
        self.feed = ProgressFeed()
        self.cache = ResultCache()
        self.limiter = WorkLimiter(lambda: self.settings.max_background_jobs,
                                   {k.name: k.max_running for k in KINDS.values() if k.max_running})
        self.queue = JobQueue(engine, lambda: self.settings, self.feed)
        self.scheduler = Scheduler(engine, self.queue, lambda: self.settings)
        self.worker = Worker(self)
        self.queue.wake = self.worker.wake
        self.uploads = UploadService(self)
        self.gateway = Gateway(engine, lambda: self.settings, providers, feed=self.feed,
                               settings_manager=settings_manager)
        self.knowledge = KnowledgeBase(engine, lambda: self.settings)
        self.chat = ChatService(self)
        self.memory = MemoryService(self)
        self.runs = RunService(self)

    @property
    def settings(self):
        return self.settings_manager.current        # always the live (hot-reloaded) settings

    @contextmanager
    def unit_of_work(self):
        changes: list[Change] = []
        with open_store(self.engine) as store:
            yield Services(store, self.settings, changes, self.cache)
            enqueue_hook_jobs(self.queue, store.session, changes)   # saved WITH the changes, or not at all

    def start_background(self) -> None:
        """Start the scheduler and worker (assistant serve)."""
        self.scheduler.ensure_system_schedules()
        self.worker.start()

    def stop_background(self) -> None:
        self.worker.stop()
        self.knowledge.close()          # let go of the vector store's files
        self.runs.close()               # and of the run checkpoints file


__all__ = ["AppContext", "Services", "OutsideBoundaryError", "PreconditionRequired", "PreconditionFailed",
           "FileTooLargeError", "NotTextFileError", "FileContent"]
