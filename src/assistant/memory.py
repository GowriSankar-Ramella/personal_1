"""Long-term memory: what the assistant knows about the user, shared by every assistant and
conversation, kept tidy over time, and always under the user's control.

Every memory records WHERE it came from and HOW SURE the assistant is:
    evidence    [{"source": "conversation:<id>/message:<id>", "quote": "...", "at": ..., "effect": "stated"}]
    confidence  0.95 the user said it / confirmed it;  0.7 learned from a conversation;  lowered by contradictions
    status      active | conflict (used, but marked uncertain) | stale | expired | superseded

How memories get in:
    remember()   the user asked ("remember that I prefer short emails")       -> 0.95
    learn job    after a conversation goes quiet (memory_learn_delay_minutes), the model lists facts the
                 USER stated; each must quote the message it came from, and the quote is checked
                 (no quote found = not learned). Confidence 0.7.
    The same key ("home_city") with the same meaning confirms the memory (+0.1); a different value
    from the user REPLACES it (the old one is kept as "superseded"); a different value only inferred
    makes BOTH "conflict" until the user decides.

How they are kept tidy (the daily "memory.maintain" job):
    duplicates merged (evidence kept) · expired facts marked · facts nobody confirmed for
    memory_stale_days marked stale · same key with different values marked conflict ·
    facts compared with the user's documents (memory_check_documents): a document that disagrees
    turns the memory into a conflict and is added to its evidence.

What the user controls:
    explain(id)        "why do you believe this?" sources, quotes, confidence, changes, conflicts
    correct / confirm  fix it, or say it is right (confidence 0.95, conflict cleared)
    forget(id)         to the trash (can be restored);  never_keep=True: removed for good, with its
                       history, and blocked: it is not learned again (the block keeps only a fingerprint
                       of the words, not the words). Only the user asking to remember it lifts the block.
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timedelta

from langchain_core.messages import HumanMessage, SystemMessage
from sqlalchemy import select
from sqlalchemy.orm import Session

from assistant.config import MissingApiKeyError
from assistant.domain import Memory, utc_now
from assistant.jobs import JobKind, register
from assistant.llm.errors import LLMExhaustedError, LLMRequestError
from assistant.models import MemoryBlockRow, MemoryProgressRow
from assistant.repository import DataError, NotFoundError
from assistant.store import open_store

log = logging.getLogger("assistant.memory")

STATED, LEARNED = 0.95, 0.7
USED = ("active", "conflict")                      # statuses that reach the assistants' prompts
LIVE = ("active", "conflict", "stale")             # statuses that new facts are compared with
USER_EFFECTS = {"stated", "confirmed_by_user", "corrected"}
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_STOP = set("a an the to and or of for on in at by with is are was be my i me i'm im user user's".split())


def words(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in _STOP}


def similar(a: str, b: str) -> float:
    wa, wb = words(a), words(b)
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def fingerprint(text: str) -> str:
    return hashlib.sha256(" ".join(sorted(words(text))).encode()).hexdigest()


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())


def _evidence(source: str, quote: str, effect: str, **extra) -> dict:
    return {"source": source, "quote": quote[:500], "at": utc_now().isoformat(), "effect": effect, **extra}


def _ai_errors():
    return (LLMRequestError, LLMExhaustedError, MissingApiKeyError)


class MemoryService:
    def __init__(self, ctx):
        self.ctx = ctx

    # ---- reading -------------------------------------------------------------------

    @staticmethod
    def as_dict(m: Memory) -> dict:
        return {"id": m.id, "content": m.content, "key": m.key, "kind": m.kind, "status": m.status,
                "confidence": round(m.confidence, 2), "source": m.source, "evidence": m.evidence,
                "last_confirmed_at": m.last_confirmed_at, "expires_at": m.expires_at,
                "superseded_by": m.superseded_by, "created_at": m.created_at, "updated_at": m.updated_at,
                "version": m.version}

    def list(self, status: str | None = None, include_hidden: bool = False) -> list[dict]:
        with open_store(self.ctx.engine) as store:
            found = store.memories.list(limit=None, **({"status": status} if status else {}))
        if not status and not include_hidden:
            found = [m for m in found if m.status in LIVE]
        return [self.as_dict(m) for m in sorted(found, key=lambda m: (-m.confidence, m.content))]

    def get(self, memory_id: str) -> dict:
        with open_store(self.ctx.engine) as store:
            return self.as_dict(store.memories.get(memory_id))

    def overview(self) -> dict:
        """What the assistant knows, at a glance: how much, how sure, from where, what needs a decision."""
        everything = self.list(include_hidden=True)
        live = [m for m in everything if m["status"] in LIVE]

        def origin(m):
            source = (m["evidence"][0]["source"] if m["evidence"] else m["source"]) or "unknown"
            return source.split(":", 1)[0]
        count = lambda items, key: dict(sorted(  # noqa: E731
            {k: sum(1 for m in items if key(m) == k) for k in {key(m) for m in items}}.items()))
        return {"total": len(live), "by_status": count(everything, lambda m: m["status"]),
                "by_kind": count(live, lambda m: m["kind"]), "by_origin": count(live, origin),
                "used_in_answers": len(self.for_prompt(limit=10_000)),
                "needs_a_decision": [{"id": m["id"], "content": m["content"], "key": m["key"]}
                                     for m in live if m["status"] == "conflict"],
                "least_sure": [{"id": m["id"], "content": m["content"], "confidence": m["confidence"]}
                               for m in sorted(live, key=lambda m: m["confidence"])[:5]],
                "stale": [{"id": m["id"], "content": m["content"]} for m in live if m["status"] == "stale"]}

    def for_prompt(self, limit: int = 40) -> list[str]:
        """What the assistants are told, most certain first; uncertain facts say so."""
        minimum = self.ctx.settings.memory_min_confidence
        with open_store(self.ctx.engine) as store:
            found = [m for m in store.memories.list(limit=None) if m.status in USED and m.confidence >= minimum]
        found.sort(key=lambda m: (m.status != "active", -m.confidence))
        out = []
        for m in found[:limit]:
            line = m.content
            if m.kind != "fact":
                line += f" ({m.kind})"
            if m.status == "conflict":
                line += " [uncertain: something disagrees with this; ask the user before relying on it]"
            out.append(line)
        return out

    def explain(self, memory_id: str) -> dict:
        """Why do you believe this?"""
        with open_store(self.ctx.engine) as store:
            m = store.memories.get(memory_id, include_deleted=True)
            history = store.memories.history(memory_id)
            others = [o for o in store.memories.list(limit=None) if o.id != m.id and m.key and o.key == m.key]
        lines = [f"I believe: \"{m.content}\" (confidence {m.confidence:.2f}, {m.status}).",
                 "Because:" if m.evidence else "I have no recorded source for this."]
        for e in m.evidence:
            verb = {"stated": "you said", "confirmed": "it came up again", "confirmed_by_user": "you confirmed it",
                    "corrected": "you corrected it", "learned": "I learned it from what you wrote",
                    "contradicted": "this DISAGREES", "supported": "this agrees",
                    "merged": "a duplicate was merged into it"}.get(e.get("effect"), e.get("effect"))
            lines.append(f"  - {verb} ({e.get('source')}, {str(e.get('at'))[:10]})"
                         + (f": \"{e['quote']}\"" if e.get("quote") else ""))
        if m.status == "conflict":
            lines.append("It is marked uncertain: use `memory confirm` or `memory correct` to settle it.")
        if m.superseded_by:
            lines.append(f"It was replaced by memory {m.superseded_by}.")
        for o in others:
            lines.append(f"Another memory answers the same question ({m.key}): \"{o.content}\" ({o.status}).")
        return {"memory": self.as_dict(m), "explanation": "\n".join(lines),
                "history": [{"version": h.version, "action": h.action, "changed": h.changed_fields,
                             "by": h.actor, "at": h.at} for h in history],
                "related": [self.as_dict(o) for o in others]}

    # ---- the user's controls ---------------------------------------------------------

    def remember(self, content: str, key: str = "", kind: str = "fact", source: str = "user",
                 expires_at: datetime | None = None, actor: str = "user") -> dict:
        content = content.strip()
        if not content:
            raise DataError("there is nothing to remember")
        return self.learn({"content": content, "key": key, "kind": kind, "expires_at": expires_at},
                          _evidence(source, content, "stated"), STATED, stated=True, actor=actor)

    def correct(self, memory_id: str, content: str | None = None, actor: str = "user", **fields) -> dict:
        with open_store(self.ctx.engine) as store:
            m = store.memories.get(memory_id)
            changes = {k: v for k, v in fields.items() if k in ("key", "kind", "expires_at") and v is not None}
            if content and content.strip() != m.content:
                changes["content"] = content.strip()
            changes |= {"confidence": STATED, "status": "active", "last_confirmed_at": utc_now(),
                        "evidence": m.evidence + [_evidence("user", content or m.content, "corrected")]}
            new = store.memories.update(m.id, changes, m.version, actor)
            self._settle_key(store, new, actor)
            return self.as_dict(new)

    def confirm(self, memory_id: str, actor: str = "user") -> dict:
        return self.correct(memory_id, None, actor)

    def _settle_key(self, store, chosen: Memory, actor: str) -> None:
        """The user settled a question: other memories with the same key are replaced."""
        if not chosen.key:
            return
        for o in store.memories.list(limit=None, key=chosen.key):
            if o.id != chosen.id and o.status in LIVE:
                store.memories.update(o.id, {"status": "superseded", "superseded_by": chosen.id}, o.version, actor)

    def forget(self, memory_id: str, never_keep: bool = False, actor: str = "user") -> dict:
        with open_store(self.ctx.engine) as store:
            m = store.memories.get(memory_id, include_deleted=True)
            if never_keep:
                store.memories.purge(m.id, actor)
                store.session.add(MemoryBlockRow(key=m.key, content_norm=fingerprint(m.content), created_at=utc_now()))
                return {"id": m.id, "forgotten": "for good", "blocked": True,
                        "message": "removed with its history, and it will not be learned again"}
            if m.deleted_at is None:
                store.memories.delete(m.id, actor)
            return {"id": m.id, "forgotten": "to the trash", "blocked": False,
                    "message": "moved to the trash; it can be restored"}

    # ---- learning ------------------------------------------------------------------------

    def _blocks(self, session, content: str, key: str) -> list[MemoryBlockRow]:
        fp = fingerprint(content)
        return [b for b in session.scalars(select(MemoryBlockRow)) if b.content_norm == fp or (key and b.key == key)]

    def learn(self, fact: dict, evidence: dict, confidence: float, stated: bool, actor: str) -> dict:
        """Add a fact, or fold it into what is already known. Returns {"action", "memory"}."""
        evidence = {"at": utc_now().isoformat(), "quote": "", **evidence}
        content, key = fact["content"].strip(), (fact.get("key") or "").strip().lower()[:200]
        kind = fact.get("kind") if fact.get("kind") in ("fact", "preference", "instruction") else "fact"
        now = utc_now()
        with open_store(self.ctx.engine) as store:
            blocks = self._blocks(store.session, content, key)
            if blocks and not stated:
                return {"action": "blocked", "memory": None}
            for b in blocks:                     # the user asks again themselves: their request wins
                store.session.delete(b)
            known = [m for m in store.memories.list(limit=None) if m.status in LIVE]
            same_key = [m for m in known if key and m.key == key]
            for m in same_key or [m for m in known if similar(m.content, content) >= 0.8]:
                if similar(m.content, content) >= (0.6 if same_key else 0.8):          # the same fact again
                    new = store.memories.update(m.id, {
                        "confidence": max(min(0.95, m.confidence + 0.1), confidence if stated else 0),
                        "status": "active", "last_confirmed_at": now,
                        "evidence": m.evidence + [{**evidence, "effect": "confirmed"}]}, m.version, actor)
                    return {"action": "confirmed", "memory": self.as_dict(new)}
            if same_key and stated:                     # the user says something new: it replaces the old
                created = store.memories.add(Memory(content=content, key=key, kind=kind, source=evidence["source"],
                                                    confidence=confidence, evidence=[evidence],
                                                    last_confirmed_at=now, expires_at=fact.get("expires_at")), actor)
                for m in same_key:
                    store.memories.update(m.id, {"status": "superseded", "superseded_by": created.id}, m.version, actor)
                return {"action": "replaced", "memory": self.as_dict(created),
                        "replaced": [m.id for m in same_key]}
            status = "conflict" if same_key else "active"
            created = store.memories.add(Memory(content=content, key=key, kind=kind, source=evidence["source"],
                                                confidence=max(0.0, confidence - (0.2 if same_key else 0)),
                                                status=status, evidence=[evidence], last_confirmed_at=now,
                                                expires_at=fact.get("expires_at")), actor)
            for m in same_key:
                store.memories.update(m.id, {"status": "conflict", "confidence": max(0.0, m.confidence - 0.2),
                                             "evidence": m.evidence + [{**evidence, "effect": "contradicted",
                                                                        "by_memory": created.id}]}, m.version, actor)
            return {"action": "conflict" if same_key else "added", "memory": self.as_dict(created)}

    LEARN = """\
Read the user's messages and list durable facts ABOUT THE USER that the user stated (their
preferences, people, places, how they like things done). Not: one-off requests, the assistant's
words, guesses, or anything about other people's private data (health, passwords, money).
"quote" must be copied exactly from the message. "key" names the question the fact answers
(snake_case, e.g. "home_city", "email_style"), or "" if none.
{"facts": [{"content": "short statement", "key": "...", "kind": "fact|preference|instruction",
"message": "M3", "quote": "exact words", "expires": "YYYY-MM-DD or null"}]}"""

    def learn_from_conversation(self, conversation_id: str) -> dict:
        from assistant.agents.prompts import prompt_version_of
        with Session(self.ctx.engine) as session:
            progress = session.get(MemoryProgressRow, conversation_id)
            since = progress.learned_upto if progress else None
        messages = [m for m in self.ctx.chat.messages(conversation_id) if m.role == "user"
                    and (since is None or m.created_at > since)]
        if not messages:
            return {"learned": 0, "message": "nothing new"}
        labelled = {f"M{n}": m for n, m in enumerate(messages, 1)}
        user = "\n\n".join(f"[{label}] {m.content[:4000]}" for label, m in labelled.items())
        system = "TASK: memory.learn\n" + self.LEARN + "\nReply with ONE JSON object only, no other text."
        from assistant.runs.engine import parse_json
        result = self.ctx.gateway.invoke([SystemMessage(system), HumanMessage(user)], assistant="memory",
                                         prompt_version=prompt_version_of(system),
                                         meta={"task": "memory.learn", "conversation_id": conversation_id})
        data = parse_json(result.message.content) or {}
        outcomes, rejected = [], []
        for fact in data.get("facts") or []:
            if not isinstance(fact, dict) or not str(fact.get("content") or "").strip():
                continue
            message = labelled.get(str(fact.get("message")))
            quote = str(fact.get("quote") or "")
            if message is None or not quote.strip() or _norm(quote) not in _norm(message.content):
                rejected.append(fact.get("content"))           # no real source: not learned
                continue
            expires = None
            if fact.get("expires"):
                try:
                    expires = datetime.fromisoformat(str(fact["expires"])).replace(tzinfo=utc_now().tzinfo)
                except ValueError:
                    pass
            source = f"conversation:{conversation_id}/message:{message.id}"
            outcome = self.learn({"content": str(fact["content"])[:500], "key": fact.get("key") or "",
                                  "kind": fact.get("kind"), "expires_at": expires},
                                 _evidence(source, quote, "learned"), LEARNED, stated=False, actor="memory.learn")
            outcomes.append(outcome["action"])
        with Session(self.ctx.engine) as session, session.begin():
            row = session.get(MemoryProgressRow, conversation_id)
            upto = max(m.created_at for m in messages)
            if row is None:
                session.add(MemoryProgressRow(conversation_id=conversation_id, learned_upto=upto))
            else:
                row.learned_upto = upto
        return {"learned": outcomes.count("added"), "outcomes": outcomes, "rejected_without_source": rejected}

    # ---- keeping it tidy ------------------------------------------------------------------

    CHECK = """\
Does the PASSAGE from the user's documents agree with, contradict, or say nothing about the FACT?
{"verdict": "agrees|contradicts|unrelated", "quote": "the words in the passage that decide it"}"""

    def maintain(self, now: datetime | None = None, check_documents: bool | None = None) -> dict:
        now = now or utc_now()
        s = self.ctx.settings
        report = {"merged": 0, "expired": 0, "stale": 0, "conflicts": 0, "checked": 0, "contradicted": 0,
                  "notes": []}
        with open_store(self.ctx.engine) as store:
            repo = store.memories
            live = [m for m in repo.list(limit=None) if m.status in LIVE]
            # 1. duplicates: keep the surer one, carry the other's evidence over, trash the other
            gone = set()
            for i, a in enumerate(live):
                for b in live[i + 1:]:
                    if a.id in gone or b.id in gone or a.kind != b.kind or (a.key and b.key and a.key != b.key):
                        continue
                    if similar(a.content, b.content) >= 0.8:
                        keep, drop = (a, b) if (a.confidence, a.updated_at) >= (b.confidence, b.updated_at) else (b, a)
                        keep = repo.get(keep.id)
                        repo.update(keep.id, {"evidence": keep.evidence + drop.evidence + [
                            _evidence(f"memory:{drop.id}", drop.content, "merged")],
                            "confidence": max(keep.confidence, drop.confidence), "key": keep.key or drop.key},
                            keep.version, "memory.maintain")
                        repo.delete(drop.id, "memory.maintain")
                        gone.add(drop.id)
                        report["merged"] += 1
            live = [repo.get(m.id) for m in live if m.id not in gone]
            stale_before = now - timedelta(days=s.memory_stale_days)
            for m in live:
                # 2. expired   3. stale (only facts the user never stated or confirmed)
                if m.expires_at and m.expires_at <= now:
                    repo.update(m.id, {"status": "expired"}, m.version, "memory.maintain")
                    report["expired"] += 1
                elif (m.status == "active" and (m.last_confirmed_at or m.created_at) < stale_before
                      and not any(e.get("effect") in USER_EFFECTS for e in m.evidence)):
                    repo.update(m.id, {"status": "stale"}, m.version, "memory.maintain")
                    report["stale"] += 1
            # 4. the same question with different answers
            by_key: dict[str, list] = {}
            for m in repo.list(limit=None):
                if m.key and m.status in ("active",):
                    by_key.setdefault(m.key, []).append(m)
            for group in by_key.values():
                if len(group) > 1 and any(similar(a.content, b.content) < 0.6 for a in group for b in group):
                    for m in group:
                        repo.update(m.id, {"status": "conflict"}, m.version, "memory.maintain")
                        report["conflicts"] += 1
        if s.memory_check_documents if check_documents is None else check_documents:
            self._check_documents(now, report)
        self.ctx.feed.publish("memory", {"event": "maintained", **{k: v for k, v in report.items() if k != "notes"}})
        return report

    def _check_documents(self, now: datetime, report: dict, limit: int = 20) -> None:
        from assistant.agents.prompts import prompt_version_of
        from assistant.knowledge.retrieval import Retriever
        from assistant.runs.engine import parse_json
        with open_store(self.ctx.engine) as store:
            due = [m for m in store.memories.list(limit=None) if m.status in USED and m.kind == "fact"
                   and (m.checked_at is None or m.checked_at < now - timedelta(days=30))][:limit]
        if not due:
            return
        try:
            retriever = Retriever(self.ctx.knowledge, self.ctx.queue)
        except Exception as err:                                # no knowledge base yet
            report["notes"].append(f"documents not checked: {err}")
            return
        system = "TASK: memory.check\n" + self.CHECK + "\nReply with ONE JSON object only, no other text."
        for m in due:
            try:
                found = retriever.search(m.content, assistant="memory", top_k=2)
            except Exception as err:
                report["notes"].append(f"documents not checked: {err}")
                return
            verdicts = []
            for hit in found.hits if found.answerable else []:
                try:
                    answer = self.ctx.gateway.invoke(
                        [SystemMessage(system), HumanMessage(f"FACT: {m.content}\n\nPASSAGE ({hit.path}):\n{hit.text[:2000]}")],
                        assistant="memory", prompt_version=prompt_version_of(system),
                        meta={"task": "memory.check", "memory": m.id})
                except _ai_errors() as err:
                    report["notes"].append(f"documents not checked (model unavailable: {type(err).__name__})")
                    return
                data = parse_json(answer.message.content) or {}
                if data.get("verdict") in ("agrees", "contradicts"):
                    verdicts.append((data["verdict"], hit, str(data.get("quote") or hit.text[:200])))
            with open_store(self.ctx.engine) as store:
                current = store.memories.get(m.id)
                changes = {"checked_at": now}
                for verdict, hit, quote in verdicts:
                    source = f"document:{hit.workspace}/{hit.path}"
                    if verdict == "contradicts":
                        changes["status"] = "conflict"
                        changes["confidence"] = max(0.0, current.confidence - 0.2)
                        report["contradicted"] += 1
                    changes.setdefault("evidence", list(current.evidence)).append(
                        _evidence(source, quote, "contradicted" if verdict == "contradicts" else "supported"))
                store.memories.update(m.id, changes, current.version, "memory.maintain")
            report["checked"] += 1

    def schedule_learning(self, session, conversation_id: str) -> None:
        """Called after a chat turn: learn once the conversation has been quiet for a while."""
        if not self.ctx.settings.memory_auto_learn:
            return
        run_at = utc_now() + timedelta(minutes=self.ctx.settings.memory_learn_delay_minutes)
        self.ctx.queue.enqueue(session, "memory.learn", {"conversation_id": conversation_id}, run_at=run_at,
                               dedupe_key=f"learn:{conversation_id}", reason="learn what the user said")


def run_learn(job) -> dict:
    try:
        return job.app.memory.learn_from_conversation(job.payload["conversation_id"])
    except NotFoundError:
        return {"learned": 0, "message": "the conversation is gone"}


def run_maintain(job) -> dict:
    return job.app.memory.maintain()


register(JobKind("memory.learn", run_learn, priority=2, max_running=1))
register(JobKind("memory.maintain", run_maintain, priority=2, max_running=1))

__all__ = ["MemoryService", "similar", "fingerprint"]
