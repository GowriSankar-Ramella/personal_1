"""Load the seed world (notes, tasks, calendar, conversations) into the store.

The seed files are "realistically untidy", so this importer is forgiving:
  - it accepts a few common field names (title/name/subject, body/content/text...),
  - dates without a time zone are read in the user's time zone,
  - a bad row is skipped and reported, never fatal,
  - running it twice adds nothing new (seed ids are kept, prefixed "seed-"),
    so an import that was cancelled or interrupted can simply be run again.
  - on_item(n, source) is called before each item: the import job (M4) uses it
    to save every few items, report progress and notice a cancel.
"""
import hashlib
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from assistant.domain import Conversation, Event, Message, Note, Project, Task, TaskStatus
from assistant.repository import DataError, NotFoundError

ACTOR = "seed-import"
DONE_WORDS = {"done", "completed", "complete", "closed", "finished"}


def _pick(item: dict, *names, default=None):
    for name in names:
        if item.get(name) not in (None, ""):
            return item[name]
    return default


def _items(data, key: str) -> list:
    """Accept either a list, or an object holding the list under `key` (or any list)."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if isinstance(data.get(key), list):
            return data[key]
        return next((v for v in data.values() if isinstance(v, list)), [])
    return []


def _time(value, zone: ZoneInfo) -> datetime | None:
    """'2026-03-10', '2026-03-10T09:00', '2026-03-10T09:00:00Z' -> aware datetime."""
    if value in (None, ""):
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        parsed = datetime.combine(date.fromisoformat(text[:10]), time())
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=zone)


def _seed_id(prefix: str, raw_id, fallback: str) -> str:
    if raw_id not in (None, ""):
        return f"seed-{raw_id}"[:64]
    return f"seed-{prefix}-" + hashlib.sha1(fallback.encode("utf-8")).hexdigest()[:16]


class SeedImporter:
    def __init__(self, store, seed_dir: Path, timezone: str,
                 on_item: Callable[[int, str], None] | None = None):
        self.store = store
        self.on_item = on_item
        self.seen = 0
        self.seed_dir = Path(seed_dir)
        self.zone = ZoneInfo(timezone)
        self.counts: dict[str, int] = {}
        self.skipped: list[str] = []

    def run(self) -> "SeedImporter":
        if not self.seed_dir.exists():
            raise FileNotFoundError(f"seed folder not found: {self.seed_dir} (set DA_SEED_DIR)")
        self._notes()
        self._tasks()
        self._events()
        self._conversations()
        return self

    # ---- helpers ---------------------------------------------------------

    def _load(self, relative: str):
        path = self.seed_dir / relative
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def _tick(self, source: str) -> None:
        self.seen += 1
        if self.on_item:
            self.on_item(self.seen, source)

    def _save(self, repo_name: str, record, source: str) -> None:
        repo = self.store.repo(repo_name)
        try:
            repo.get(record.id, include_deleted=True)
            return                                  # already imported earlier
        except NotFoundError:
            pass
        try:
            repo.add(record, actor=ACTOR)
            self.counts[repo_name] = self.counts.get(repo_name, 0) + 1
        except DataError as err:
            self.skipped.append(f"{source}: {err}")

    def _build(self, model, source: str, **fields):
        try:
            return model(**fields)
        except (ValidationError, ValueError, TypeError) as err:
            reason = err.errors()[0]["msg"] if isinstance(err, ValidationError) else str(err)
            self.skipped.append(f"{source}: {reason}")
            return None

    def _project_id(self, name) -> str | None:
        if not name:
            return None
        project = self._build(Project, "project", id=_seed_id("project", str(name).lower().replace(" ", "-"), ""),
                              name=str(name))
        if project:
            self._save("projects", project, f"project {name}")
        return project.id if project else None

    def _stamps(self, item: dict) -> dict:
        created = _time(_pick(item, "created_at", "created", "timestamp", "date"), self.zone)
        updated = _time(_pick(item, "updated_at", "updated", "modified"), self.zone) or created
        return {k: v for k, v in (("created_at", created), ("updated_at", updated)) if v}

    # ---- each kind -------------------------------------------------------

    def _notes(self):
        for i, item in enumerate(_items(self._load("notes/notes.json"), "notes")):
            source = f"notes.json #{i + 1}"
            self._tick(source)
            tags = _pick(item, "tags", default=[])
            note = self._build(
                Note, source, id=_seed_id("note", item.get("id"), json.dumps(item, sort_keys=True)),
                title=_pick(item, "title", "name", "subject", default=""),
                body=_pick(item, "body", "content", "text", default=""),
                tags=tags if isinstance(tags, list) else [t.strip() for t in str(tags).split(",") if t.strip()],
                project_id=self._project_id(item.get("project")), **self._stamps(item))
            if note:
                self._save("notes", note, source)

    def _tasks(self):
        for i, item in enumerate(_items(self._load("tasks/tasks.json"), "tasks")):
            source = f"tasks.json #{i + 1}"
            self._tick(source)
            status = str(_pick(item, "status", "state", default="open")).lower()
            done = status in DONE_WORDS or item.get("done") is True or item.get("completed") is True
            task = self._build(
                Task, source, id=_seed_id("task", item.get("id"), json.dumps(item, sort_keys=True)),
                title=_pick(item, "title", "name", "task", default=""),
                status=TaskStatus.DONE if done else TaskStatus.OPEN,
                due=_time(_pick(item, "due", "due_date", "deadline"), self.zone),
                notes=_pick(item, "notes", "description", "details", default=""),
                project_id=self._project_id(item.get("project")), **self._stamps(item))
            if task:
                self._save("tasks", task, source)

    def _events(self):
        for i, item in enumerate(_items(self._load("calendar/events.json"), "events")):
            source = f"events.json #{i + 1}"
            self._tick(source)
            zone_name = _pick(item, "timezone", "tz", "time_zone", default=str(self.zone))
            try:
                zone = ZoneInfo(zone_name)
            except Exception:
                self.skipped.append(f"{source}: unknown time zone {zone_name!r}")
                continue
            start = _time(_pick(item, "start", "start_time", "starts_at"), zone)
            all_day = bool(item.get("all_day")) or (isinstance(item.get("start"), str) and len(item["start"]) == 10)
            end = _time(_pick(item, "end", "end_time", "ends_at"), zone)
            if start and not end:
                end = start + (timedelta(days=1) if all_day else timedelta(hours=1))
            event = self._build(
                Event, source, id=_seed_id("event", item.get("id"), json.dumps(item, sort_keys=True)),
                title=_pick(item, "title", "name", "summary", default=""), start=start, end=end,
                timezone=zone_name, location=_pick(item, "location", "where", default=""), all_day=all_day,
                project_id=self._project_id(item.get("project")))
            if event:
                self._save("events", event, source)

    def _conversations(self):
        folder = self.seed_dir / "conversations"
        if not folder.exists():
            return
        for path in sorted(folder.glob("*.json")):
            self._tick(path.name)
            data = json.loads(path.read_text(encoding="utf-8"))
            meta = data if isinstance(data, dict) else {}
            conversation = self._build(
                Conversation, path.name, id=_seed_id("conv", meta.get("id") or path.stem, ""),
                title=_pick(meta, "title", "topic", "name", default=path.stem), **self._stamps(meta))
            if not conversation:
                continue
            self._save("conversations", conversation, path.name)
            for n, turn in enumerate(_items(data, "messages")):
                role = str(_pick(turn, "role", "speaker", "from", default="user")).lower()
                message = self._build(
                    Message, f"{path.name} message {n + 1}",
                    id=_seed_id("msg", f"{path.stem}-m{n + 1}", ""), conversation_id=conversation.id,
                    role=role if role in ("assistant", "system") else "user",
                    content=_pick(turn, "content", "text", "message", default=""), **self._stamps(turn))
                if message:
                    self._save("messages", message, f"{path.name} message {n + 1}")
