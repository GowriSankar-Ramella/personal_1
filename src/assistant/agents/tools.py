"""The tools the assistants may use. Every change goes through the services
(services.py), the same rules and checks as the API, recorded as actor
"agent:<assistant>" in the record history.

Tools that change something take an id OR a title. A title that matches
several records is never guessed: the tool returns the options and changes
nothing, so the assistant has to ask the user ("which report?").

Each tool opens its own unit of work, so a change is saved when the tool
finishes, even if the model call that follows fails.
"""
import functools
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from langchain_core.tools import StructuredTool
from pydantic import ValidationError

from assistant.domain import TaskStatus
from assistant.repository import DataError, NotFoundError

MAX_LISTED = 25


class ToolBox:
    """Makes the tools for one assistant, bound to the app and one conversation."""

    def __init__(self, ctx, assistant: str, conversation_id: str | None):
        self.ctx = ctx
        self.assistant = assistant
        self.actor = f"agent:{assistant}"
        self.conversation_id = conversation_id
        self.actions: list[dict] = []          # what was changed, for the answer's meta
        self.sources: list[dict] = []          # M6: passages shown to the model, labelled S1, S2, ...
        self.searches: list[dict] = []         # M6: each document search and whether it found an answer

    # ---- helpers ----------------------------------------------------------------

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.ctx.settings.timezone)

    def when(self, text: str) -> datetime:
        """'2026-12-18T10:00' (user's time zone) or with an explicit offset."""
        value = datetime.fromisoformat(text)
        return value if value.tzinfo else value.replace(tzinfo=self.zone)

    def local(self, value: datetime | None) -> str | None:
        return value.astimezone(self.zone).strftime("%a %Y-%m-%d %H:%M") if value else None

    def _did(self, action: str, **details) -> None:
        self.actions.append({"action": action, **details})

    @staticmethod
    def _matches(records, ref: str, label) -> list:
        """Exact id, else exact title, else titles containing the words."""
        ref_l = ref.strip().lower()
        by_id = [r for r in records if r.id == ref]
        if by_id:
            return by_id
        exact = [r for r in records if label(r).lower() == ref_l]
        if exact:
            return exact
        return [r for r in records if ref_l in label(r).lower()]

    def _pick(self, records, ref: str, kind: str, describe):
        found = self._matches(records, ref, lambda r: r.title)
        if not found:
            return None, f"No {kind} matches '{ref}'. Nothing was changed."
        if len(found) > 1:
            return None, json.dumps({"ambiguous": True, "nothing_changed": True,
                                     "message": f"'{ref}' matches {len(found)} {kind}s. Ask the user which one.",
                                     "options": [describe(r) for r in found[:MAX_LISTED]]}, ensure_ascii=False)
        return found[0], None

    @staticmethod
    def safely(fn):
        """Turn rule violations into a message the model can read and fix, instead of a crash."""
        @functools.wraps(fn)          # keeps the argument names and types, which become the tool's schema
        def wrapper(**kwargs):
            try:
                return fn(**kwargs)
            except (DataError, ValidationError, ValueError) as err:
                return f"Error: {err}. Nothing was changed."
        return wrapper

    def tool(self, fn, description: str) -> StructuredTool:
        return StructuredTool.from_function(func=self.safely(fn), name=fn.__name__,
                                            description=description, infer_schema=True)

    # ---- memories (all assistants) ----------------------------------------------

    def memories(self) -> list[str]:
        return self.ctx.memory.for_prompt()

    def remember(self, fact: str, key: str = "", kind: str = "fact") -> str:
        source = f"conversation:{self.conversation_id}" if self.conversation_id else f"assistant:{self.assistant}"
        outcome = self.ctx.memory.remember(fact, key=key, kind=kind if kind in ("fact", "preference", "instruction")
                                           else "fact", source=source, actor=self.actor)
        if outcome["action"] == "blocked":
            return "The user asked never to keep this. Nothing was saved."
        memory = outcome["memory"]
        self._did("remembered", memory_id=memory["id"], fact=memory["content"], outcome=outcome["action"])
        return (f"{outcome['action'].capitalize()}. I will remember: {memory['content']} (memory id {memory['id']})"
                + (f"; it replaced {', '.join(outcome['replaced'])}" if outcome.get("replaced") else ""))

    def list_memories(self) -> str:
        items = [{"id": m["id"], "fact": m["content"], "status": m["status"], "confidence": m["confidence"],
                  "source": m["source"]} for m in self.ctx.memory.list()]
        return json.dumps(items, ensure_ascii=False) if items else "Nothing remembered yet."

    def why_do_you_believe(self, memory_id: str) -> str:
        return self.ctx.memory.explain(memory_id)["explanation"]

    def correct_memory(self, memory_id: str, fact: str) -> str:
        memory = self.ctx.memory.correct(memory_id, fact, actor=self.actor)
        self._did("corrected memory", memory_id=memory_id, fact=memory["content"])
        return f"Corrected: {memory['content']}"

    def forget(self, memory_id: str, never_keep: bool = False) -> str:
        fact = self.ctx.memory.get(memory_id)["content"]
        outcome = self.ctx.memory.forget(memory_id, never_keep=never_keep, actor=self.actor)
        self._did("forgot", memory_id=memory_id, fact=fact, never_keep=never_keep)
        return f"Forgotten: {fact} ({outcome['message']})"

    # ---- search (personal) ------------------------------------------------------

    def search(self, words: str) -> str:
        with self.ctx.unit_of_work() as svc:
            hits = svc.search(words, kinds=["tasks", "events", "notes"], limit=MAX_LISTED)
        return json.dumps([{"kind": h.kind, "id": h.id, "title": h.title, "snippet": h.snippet} for h in hits],
                          ensure_ascii=False) if hits else f"Nothing found for '{words}'."

    # ---- tasks --------------------------------------------------------------------

    def _task(self, t) -> dict:
        return {"id": t.id, "title": t.title, "status": t.status.value, "due": self.local(t.due)}

    def list_tasks(self, status: str = "open") -> str:
        with self.ctx.unit_of_work() as svc:
            tasks = svc.tasks.list(status=None if status == "all" else status, limit=MAX_LISTED)
        return json.dumps([self._task(t) for t in tasks], ensure_ascii=False) if tasks else "No tasks."

    def find_tasks(self, words: str) -> str:
        with self.ctx.unit_of_work() as svc:
            found = self._matches(svc.tasks.list(status=None, limit=None), words, lambda t: t.title)
        return json.dumps([self._task(t) for t in found[:MAX_LISTED]], ensure_ascii=False) if found \
            else f"No task matches '{words}'."

    def create_task(self, title: str, due: str | None = None, notes: str = "") -> str:
        with self.ctx.unit_of_work() as svc:
            task = svc.tasks.create(title, due=self.when(due) if due else None, notes=notes, actor=self.actor)
        self._did("task.created", task_id=task.id, title=task.title)
        return f"Created task {json.dumps(self._task(task), ensure_ascii=False)}"

    def complete_task(self, task: str) -> str:
        with self.ctx.unit_of_work() as svc:
            found, problem = self._pick(svc.tasks.list(status="open", limit=None), task, "open task", self._task)
            if problem:
                return problem
            done = svc.tasks.update(found.id, {"status": TaskStatus.DONE}, found.version, self.actor)
        self._did("task.completed", task_id=done.id, title=done.title)
        return f"Marked done: {done.title}"

    def update_task(self, task: str, title: str | None = None, due: str | None = None,
                    notes: str | None = None) -> str:
        changes = {k: v for k, v in {"title": title, "notes": notes}.items() if v is not None}
        if due is not None:
            changes["due"] = self.when(due) if due else None
        if not changes:
            return "Nothing to change was given."
        with self.ctx.unit_of_work() as svc:
            found, problem = self._pick(svc.tasks.list(status=None, limit=None), task, "task", self._task)
            if problem:
                return problem
            updated = svc.tasks.update(found.id, changes, found.version, self.actor)
        self._did("task.updated", task_id=updated.id, fields=sorted(changes))
        return f"Updated task {json.dumps(self._task(updated), ensure_ascii=False)}"

    # ---- calendar -------------------------------------------------------------------

    def _event(self, e) -> dict:
        return {"id": e.id, "title": e.title, "start": self.local(e.start), "end": self.local(e.end),
                "repeats": bool(e.rrule), "location": e.location}

    def _clash_text(self, clashes) -> str:
        if not clashes:
            return ""
        return " Clashes with: " + "; ".join(f"{c.title} at {self.local(c.start)}" for c in clashes[:5])

    def list_events(self, start_date: str, days: int = 7) -> str:
        start = self.when(start_date if "T" in start_date else start_date + "T00:00")
        days = max(1, min(days, 62))
        with self.ctx.unit_of_work() as svc:
            found = svc.calendar.occurrences(start, start + timedelta(days=days))
        items = [{"event_id": o.event_id, "title": o.title, "start": self.local(o.start), "end": self.local(o.end),
                  "repeats": o.recurring, "original_start": o.original_start.isoformat()} for o in found]
        return json.dumps(items[:60], ensure_ascii=False) if items else "Nothing on the calendar then."

    def find_events(self, words: str) -> str:
        with self.ctx.unit_of_work() as svc:
            found = self._matches(svc.calendar.repo.list(limit=None), words, lambda e: e.title)
        return json.dumps([self._event(e) for e in found[:MAX_LISTED]], ensure_ascii=False) if found \
            else f"No event matches '{words}'."

    def create_event(self, title: str, start: str, end: str, location: str = "") -> str:
        with self.ctx.unit_of_work() as svc:
            event, clashes = svc.calendar.create(title, self.when(start), self.when(end), location=location,
                                                 actor=self.actor)
        self._did("event.created", event_id=event.id, title=event.title)
        return f"Created event {json.dumps(self._event(event), ensure_ascii=False)}.{self._clash_text(clashes)}"

    def move_event(self, event: str, new_start: str, new_end: str) -> str:
        with self.ctx.unit_of_work() as svc:
            found, problem = self._pick(svc.calendar.repo.list(limit=None), event, "event", self._event)
            if problem:
                return problem
            if found.rrule:
                return ("This event repeats. Ask whether to move every occurrence or one; for one, use "
                        "move_occurrence with its original_start from list_events. Nothing was changed.")
            moved, clashes = svc.calendar.update(found.id, {"start": self.when(new_start), "end": self.when(new_end)},
                                                 found.version, self.actor)
        self._did("event.moved", event_id=moved.id, title=moved.title)
        return f"Moved: {json.dumps(self._event(moved), ensure_ascii=False)}.{self._clash_text(clashes)}"

    def move_occurrence(self, event_id: str, original_start: str, new_start: str, new_end: str) -> str:
        with self.ctx.unit_of_work() as svc:
            current = svc.calendar.get(event_id)
            event, clashes = svc.calendar.move_occurrence(event_id, datetime.fromisoformat(original_start),
                                                          self.when(new_start), self.when(new_end),
                                                          current.version, self.actor)
        self._did("occurrence.moved", event_id=event_id, title=event.title)
        return f"Moved one occurrence of {event.title} to {new_start}.{self._clash_text(clashes)}"

    # ---- documents (M6: docs, research, tables) ------------------------------------
    # Every passage shown to the model gets a label [S1], [S2] ... The answer must cite
    # them; chat.py checks the citations against this list and adds the Sources footer.

    def _retriever(self):
        from assistant.knowledge.retrieval import Retriever
        return Retriever(self.ctx.knowledge, self.ctx.queue)

    def _label(self, kind: str, **source) -> str:
        key = source.get("chunk_id") or source.get("key")
        for existing in self.sources:
            if key and (existing.get("chunk_id") or existing.get("key")) == key:
                return existing["label"]
        label = f"S{len(self.sources) + 1}"
        self.sources.append({"label": label, "kind": kind, **source})
        return label

    def _passages(self, result, limit_chars: int = 1500) -> str:
        if not result.answerable:
            self.searches.append({"query": result.query, "answerable": False})
            return ("NOT IN THE DOCUMENTS: " + result.reason + ". Tell the user plainly that their documents "
                    "don't answer this (you may say what they DO cover). Do not answer from general knowledge "
                    "as if it came from their documents.")
        self.searches.append({"query": result.query, "answerable": True})
        blocks = []
        for h in result.hits:
            label = self._label("passage", chunk_id=h.chunk_id, document_id=h.document_id, workspace=h.workspace,
                                path=h.path, location=h.location, stale=h.stale)
            head = f"[{label}] {h.path}" + (f", {h.location}" if h.location else "")
            if h.version_group:
                head += " (one of several versions of this document)"
            if h.stale:
                head += " [WARNING: the file changed after it was indexed; this text may be out of date]"
            lines = [head, h.text[:limit_chars]]
            for c in h.conflicts:
                lines.append(f"DISAGREEMENT with {c['other_path']} about '{c['topic']}': this says "
                             f"\"{c['this_says'][:300]}\", that says \"{c['other_says'][:300]}\". "
                             "Show the user both; do not pick one silently.")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    def search_documents(self, question: str) -> str:
        return self._passages(self._retriever().search(question, assistant=self.assistant))

    def _visible_documents(self):
        from assistant.knowledge.retrieval import Retriever
        kb = self.ctx.knowledge
        sources = Retriever(kb).allowed_sources(self.assistant)
        docs = [d for d in kb.documents() if d.source_id in sources]
        boundary = kb.boundary()
        visible = []
        for d in docs:
            try:
                boundary.resolve(d.workspace, d.path)
            except Exception:
                continue
            visible.append(d)
        return visible

    def list_documents(self, folder: str = "") -> str:
        docs = [d for d in self._visible_documents() if d.path.startswith(folder.strip("/"))]
        items = [{"path": d.path, "title": d.title, "kind": d.kind, "status": d.status,
                  "passages": d.chunks, "versions_of_same_document": bool(d.version_group),
                  **({"note": d.detail} if d.detail else {})} for d in docs[:100]]
        return json.dumps(items, ensure_ascii=False) if items else "No indexed documents are available."

    def search_in_document(self, document: str, question: str) -> str:
        docs = self._visible_documents()
        found = [d for d in docs if d.path == document or d.id == document] or \
                [d for d in docs if document.lower() in d.path.lower()]
        if not found:
            return f"No available document matches '{document}'. Use list_documents to see the paths."
        if len(found) > 1:
            return json.dumps({"ambiguous": True, "message": f"'{document}' matches several documents; pick one",
                               "options": [d.path for d in found[:MAX_LISTED]]}, ensure_ascii=False)
        return self._passages(self._retriever().search(question, assistant=self.assistant,
                                                       document_id=found[0].id))

    def read_passage(self, label: str) -> str:
        from sqlalchemy import select
        from sqlalchemy.orm import Session
        from assistant.models import KbChunkRow
        source = next((x for x in self.sources if x["label"] == label.strip("[] ")), None)
        if source is None or source["kind"] != "passage":
            return f"No passage labelled {label} was shown in this conversation turn."
        if source["document_id"] not in {d.id for d in self._visible_documents()}:
            return "That document is no longer available."
        with Session(self.ctx.knowledge.engine) as session:
            rows = list(session.scalars(select(KbChunkRow).where(KbChunkRow.document_id == source["document_id"])
                                        .order_by(KbChunkRow.ordinal)))
        at = next((n for n, r in enumerate(rows) if r.id == source["chunk_id"]), None)
        if at is None:
            return "That passage is no longer in the index (the file was re-indexed); search again."
        parts = []
        for r in rows[max(0, at - 1): at + 2]:
            lab = self._label("passage", chunk_id=r.id, document_id=r.document_id, workspace=source["workspace"],
                              path=source["path"], location=r.location, stale=source.get("stale", False))
            parts.append(f"[{lab}] {source['path']}, {r.location}\n{r.text}")
        return "\n\n".join(parts)

    def list_tables(self) -> str:
        from assistant.knowledge import tables
        items = tables.list_tables(self.ctx.knowledge, self.assistant)
        return json.dumps(items, ensure_ascii=False) if items else "No tables (spreadsheets/CSV) are available."

    def describe_table(self, table_id: str) -> str:
        from assistant.knowledge import tables
        return json.dumps(tables.describe(self.ctx.knowledge, table_id, self.assistant), ensure_ascii=False,
                          default=str)

    def query_table(self, table_id: str, sql: str) -> str:
        from assistant.knowledge import tables
        result = tables.query(self.ctx.knowledge, table_id, sql, self.assistant)
        label = self._label("table", key=f"{table_id}:{sql}", path=result["path"], location=f"query: {sql}",
                            table_id=table_id)
        return json.dumps({"label": label, **result}, ensure_ascii=False, default=str)

    # ---- which assistant gets which tools ---------------------------------------

    def for_assistant(self) -> list[StructuredTool]:
        t = self.tool
        remember = t(self.remember, "Save a lasting fact or preference about the user, e.g. "
                                    "'never schedule meetings on Fridays'. All assistants will see it. key: the "
                                    "question it answers in snake_case (e.g. 'home_city'), so a new answer "
                                    "replaces the old one. kind: fact, preference or instruction.")
        tools = [remember]
        if self.assistant == "personal":
            tools += [t(self.list_memories, "List everything remembered about the user, with ids."),
                      t(self.why_do_you_believe, "Explain why a memory is believed: its sources, quotes, "
                                                 "confidence and conflicts. memory_id from list_memories."),
                      t(self.correct_memory, "Replace a remembered fact with the user's correction."),
                      t(self.forget, "Forget one remembered fact, by its memory id (from list_memories). "
                                     "never_keep=true when the user never wants it kept: removed for good and "
                                     "not learned again."),
                      t(self.search, "Search the user's tasks, events and notes by words.")]
        if self.assistant == "tasks":
            tools += [t(self.list_tasks, "List tasks. status: 'open' (default), 'done' or 'all'."),
                      t(self.find_tasks, "Find tasks whose title contains these words. Returns ids."),
                      t(self.create_task, "Create a task. due: ISO date-time like 2026-12-18T17:00 (optional)."),
                      t(self.complete_task, "Mark an open task done. task: its id, or its title."),
                      t(self.update_task, "Change a task's title, due (ISO; empty string clears it) or notes. "
                                          "task: its id, or its title.")]
        if self.assistant == "calendar":
            tools += [t(self.list_events, "What is on the calendar from start_date (YYYY-MM-DD) for `days` days. "
                                          "Repeating events are expanded."),
                      t(self.find_events, "Find events whose title contains these words. Returns ids."),
                      t(self.create_event, "Create an event. start/end: ISO date-time like 2026-12-18T10:00."),
                      t(self.move_event, "Move a one-off event. event: its id, or its title."),
                      t(self.move_occurrence, "Move ONE occurrence of a repeating event. original_start: from "
                                              "list_events.")]
        search_docs = t(self.search_documents, "Search the user's indexed documents. Returns passages labelled "
                                               "[S1], [S2]... to cite, or says the documents don't cover it.")
        if self.assistant == "docs":
            tools += [search_docs]
        if self.assistant == "research":
            tools += [search_docs,
                      t(self.list_documents, "List the available documents (path, kind, status). folder: "
                                             "optional path prefix."),
                      t(self.search_in_document, "Search inside ONE document. document: its path (or part of it)."),
                      t(self.read_passage, "Read a passage you were shown (by label, e.g. S2) with the passages "
                                           "around it.")]
        if self.assistant == "tables":
            tools += [t(self.list_tables, "List the tables from spreadsheets and CSV files."),
                      t(self.describe_table, "Columns (with sql_name and type), sample values, blank rows and "
                                             "warnings of one table. Call before query_table."),
                      t(self.query_table, "Run ONE read-only SQL SELECT on a table, which is called t. Use the "
                                          "sql_name of each column. Returns rows and a label to cite."),
                      search_docs]
        return tools
