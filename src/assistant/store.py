"""The Store: the one object the rest of the app uses for lasting data.

    with open_store(engine) as store:
        note = store.notes.add(Note(title="Groceries"))
        store.notes.update(note.id, {"body": "milk"}, expected_version=note.version)
        hits = store.search("milk")

One `with` block = one transaction: everything inside is saved together at
the end, or (on any error, or if the laptop dies first) none of it is.
"""
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from assistant.domain import Conversation, Event, Memory, Message, Note, Project, Task, Workflow
from assistant.models import (ConversationRow, EventRow, MemoryRow, MessageRow, NoteRow, ProjectRow,
                              TaskRow, WorkflowRow)
from assistant.repository import Repository


@dataclass(frozen=True)
class Relation:
    parent: str      # e.g. "projects"
    child: str       # e.g. "tasks"
    fk: str          # the child's field that points at the parent
    on_delete: str   # "cascade": goes with the parent | "keep": stays, link cleared on purge


# THE relationship rules, in one place (also documented in docs/M2-design.md).
RELATIONS = (
    Relation("projects", "tasks", "project_id", "cascade"),
    Relation("projects", "notes", "project_id", "keep"),
    Relation("projects", "events", "project_id", "keep"),
    Relation("conversations", "messages", "conversation_id", "cascade"),
)


@dataclass(frozen=True)
class SearchHit:
    kind: str
    id: str
    title: str
    snippet: str      # matching words are wrapped in [brackets]
    score: float      # lower = better match (SQLite's bm25)


class Store:
    def __init__(self, session: Session):
        self.session = session
        self.projects = Repository(self, "projects", ProjectRow, Project, "name", ("description",))
        self.tasks = Repository(self, "tasks", TaskRow, Task, "title", ("notes",))
        self.notes = Repository(self, "notes", NoteRow, Note, "title", ("body", "tags"))
        self.events = Repository(self, "events", EventRow, Event, "title", ("location",))
        self.conversations = Repository(self, "conversations", ConversationRow, Conversation, "title")
        self.messages = Repository(self, "messages", MessageRow, Message, None, ("content",))
        self.workflows = Repository(self, "workflows", WorkflowRow, Workflow)          # not searched
        self.memories = Repository(self, "memories", MemoryRow, Memory, None, ("content",))

    KINDS = ("projects", "tasks", "notes", "events", "conversations", "messages", "workflows", "memories")

    def repo(self, kind: str) -> Repository:
        if kind not in self.KINDS:
            raise ValueError(f"unknown kind '{kind}'")
        return getattr(self, kind)

    @staticmethod
    def relations_from(parent: str, on_delete: str | None = None) -> list[Relation]:
        return [r for r in RELATIONS if r.parent == parent and on_delete in (None, r.on_delete)]

    @staticmethod
    def relations_to(child: str) -> list[Relation]:
        return [r for r in RELATIONS if r.child == child]

    def search(self, query: str, kinds: list[str] | None = None, limit: int = 20) -> list[SearchHit]:
        """Full-text search across notes, tasks, messages and more. Trash is never included."""
        match = to_fts_query(query)
        if not match:
            return []
        sql = ("SELECT kind, entity_id, title, snippet(search_index, -1, '[', ']', '…', 12) AS snip, "
               "bm25(search_index, 0, 0, 5.0, 1.0) AS score "      # a title match counts 5x
               "FROM search_index WHERE search_index MATCH :match")
        params = {"match": match, "limit": limit}
        if kinds:
            for k in kinds:
                self.repo(k)  # validates the name
            sql += " AND kind IN (" + ", ".join(f":k{i}" for i in range(len(kinds))) + ")"
            params |= {f"k{i}": k for i, k in enumerate(kinds)}
        sql += " ORDER BY score LIMIT :limit"
        rows = self.session.execute(text(sql), params)
        return [SearchHit(r.kind, r.entity_id, r.title, r.snip, r.score) for r in rows]


def to_fts_query(user_text: str) -> str:
    """Turn whatever the user typed into a safe FTS5 query.

    Each word becomes a quoted prefix term ("rep"* finds report, reports...).
    Quoting means characters like ( ) : - * " AND OR are treated as text, not
    as search syntax, so odd input can never cause an error.
    """
    words = [w for w in user_text.split() if any(c.isalnum() for c in w)]
    return " ".join('"' + w.replace('"', '""') + '"*' for w in words)


@contextmanager
def open_store(engine: Engine):
    with Session(engine) as session:
        store = Store(session)
        try:
            yield store
            session.commit()
        except BaseException:
            session.rollback()
            raise
