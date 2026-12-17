"""The meeting notes analyzer: a transcript -> summary, decisions, actions with owners and
sources, follow-up tasks, commitments that are followed until closed, and trends across meetings.

    parse ──► extract ×N (parallel, one per part of the transcript) ──► merge ──► review ─┐
                                                                         ▲          │ ok / limit
                                                                         └─ revise ◄┘ problems
                                                               ... ──► commit ──► trends ──► END

  parse    "Name: text" lines -> utterances U1, U2 ... with the speaker; first names joined to full
           names ("Ana" = "Ana Costa"); the user's aliases mapped to user_name.
  extract  the model reads one part (30 utterances) and lists actions (owner, due, the utterances
           that support it), decisions, topics, and earlier commitments now said to be done.
  merge    joins the parts: the same action mentioned twice is one action; an owner change later
           in the meeting wins and is recorded ("owner: Ana -> Raj at U40"). Sources that don't
           exist are removed; an action with no real source is dropped.
  review   self-check: the model compares the actions with the transcript (missed promises like
           "I'll sort that", wrong owners). Problems -> revise -> merge again, at most
           run_max_revisions times; what is still wrong is reported, not hidden.
  commit   idempotent: the meeting is identified by its text, each action by its words, so a
           second run updates instead of creating twice. Tasks only for the user's own actions
           and for actions nobody owns ("find out who will ..."). Replays are dry runs.
  trends   recurring topics, who keeps / breaks promises, what keeps slipping.
"""
import hashlib
import json
import operator
import re
import uuid
from datetime import date, datetime, time
from typing import Annotated, TypedDict
from zoneinfo import ZoneInfo

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from sqlalchemy import select

from assistant.domain import TaskStatus, utc_now
from assistant.jobs import JobKind, register
from assistant.models import CommitmentRow, MeetingRow
from assistant.repository import DataError, NotFoundError
from assistant.runs.engine import MODEL_STEP_RETRY, BadStepOutput, RunDefinition, StepFailed, branch_rule, define, env

PART_SIZE, PART_OVERLAP = 30, 3
_LINE = re.compile(r"^\s*(?:[\[(]?(?P<t1>\d{1,2}:\d{2}(?::\d{2})?)[\])]?\s*[-–]?\s*)?"
                   r"(?P<speaker>[A-Z][\w.'\-]*(?:\s+[A-Z][\w.'\-]*){0,3})\s*"
                   r"(?:[\[(](?P<t2>\d{1,2}:\d{2}(?::\d{2})?)[\])])?\s*[:：]\s*(?P<text>.*\S)\s*$")
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_STOP = set("a an the to and or of for on in at by with i ill i'll we well it this that be will can "
            "do does get go make sure need needs our my your their his her".split())
NOT_SPEAKERS = {"Note", "Notes", "Action", "Actions", "Agenda", "Summary", "Decision", "Http", "Https"}


# ---- helpers ---------------------------------------------------------------------------------

def words(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in _STOP}


def similar(a: str, b: str) -> float:
    wa, wb = words(a), words(b)
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def meeting_id_of(transcript: str) -> str:
    return hashlib.sha256(" ".join(transcript.lower().split()).encode()).hexdigest()[:16]


def parse_transcript(transcript: str, user_name: str = "", aliases: list[str] = ()) -> tuple[list[dict], list[str]]:
    utterances: list[dict] = []
    transcript = transcript.lstrip("\ufeff")          # a byte-order mark (Notepad, PowerShell 5.1) is not text
    for raw in transcript.splitlines():
        m = _LINE.match(raw)
        if m and m.group("speaker") not in NOT_SPEAKERS:
            utterances.append({"id": f"U{len(utterances) + 1}", "speaker": m.group("speaker").strip(),
                               "text": m.group("text").strip(), "time": m.group("t1") or m.group("t2") or ""})
        elif raw.strip() and utterances:              # a continuation of the previous speaker
            utterances[-1]["text"] += " " + raw.strip()
    names = sorted({u["speaker"] for u in utterances})
    me = {a.lower() for a in aliases} | ({"me"} if user_name else set())
    canonical = {}
    for name in names:
        if user_name and name.lower() in me:
            canonical[name] = user_name
            continue
        longer = [n for n in names if n != name and n.lower().startswith(name.lower() + " ")]
        canonical[name] = longer[0] if len(longer) == 1 else name
    for u in utterances:
        u["speaker"] = canonical[u["speaker"]]
    return utterances, sorted(set(canonical.values()))


def normalise_owner(owner: str | None, people: list[str], user_name: str, aliases: list[str]) -> str:
    owner = (owner or "").strip()
    if not owner or owner.lower() in ("unclear", "unknown", "none", "nobody", "?", "tbd"):
        return "unclear"
    low = owner.lower()
    if user_name and low in {a.lower() for a in aliases} | {user_name.lower(), "me"}:
        return user_name
    for p in people:
        if p.lower() == low or p.lower().split()[0] == low:
            return p
    return owner


def _due(value) -> str | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except ValueError:
        return None


# ---- state -----------------------------------------------------------------------------------

class MeetingState(TypedDict, total=False):
    transcript: str
    title: str
    held_on: str
    meeting_id: str
    utterances: list[dict]
    people: list[str]
    open_elsewhere: list[dict]                       # commitments from earlier meetings, still open
    parts: Annotated[list[dict], operator.add]       # one per parallel extract
    actions: list[dict]
    decisions: list[dict]
    topics: list[str]
    closed: list[dict]
    missing: list[str]                               # parts that failed (partial result)
    summary: str
    problems: list[str]
    revisions: int
    outcome: dict
    trends: dict


# ---- steps -----------------------------------------------------------------------------------

def parse(state: MeetingState, config) -> dict:
    run = env(config)
    s = run.settings
    utterances, people = parse_transcript(state["transcript"], s.user_name, s.user_aliases)
    if len(utterances) < 2:
        raise StepFailed("could not tell who said what: write the transcript as lines like 'Name: what they said'")
    with run.ctx.unit_of_work() as svc:
        meeting_id = meeting_id_of(state["transcript"])
        rows = svc.store.session.scalars(select(CommitmentRow).where(
            CommitmentRow.status == "open", CommitmentRow.meeting_id != meeting_id)
            .order_by(CommitmentRow.created_at.desc()).limit(40))
        open_elsewhere = [{"id": c.id, "owner": c.owner, "text": c.text} for c in rows]
    run.progress(f"{len(utterances)} utterances by {len(people)} people")
    return {"meeting_id": meeting_id, "utterances": utterances, "people": people,
            "open_elsewhere": open_elsewhere, "revisions": 0}


def to_parts(state: MeetingState) -> list[Send]:
    u = state["utterances"]
    starts = range(0, max(1, len(u) - PART_OVERLAP), PART_SIZE - PART_OVERLAP)
    return [Send("extract", {"part": n + 1, "lines": u[i:i + PART_SIZE], "held_on": state.get("held_on", ""),
                             "people": state["people"], "open_elsewhere": state.get("open_elsewhere", [])})
            for n, i in enumerate(starts)]


EXTRACT = """\
You read one part of a meeting transcript held on {held_on}. Lines look like 'U12 [Speaker]: text'.
People in the meeting: {people}.
List:
- "actions": follow-up work someone agreed to do. "owner": who will do it ("I'll ..." = the speaker;
  "can you ..." answered with yes = the person asked). If ownership moves later in this part, give the
  final owner and the earlier one in "previous_owner". Nobody clearly owns it: "unclear".
  "due": YYYY-MM-DD if a date follows from the meeting date, else null. "due_text": the words used
  ("by Friday"), "" if none. "utterances": ids where it was said or agreed (at least one).
- "decisions": [{{"text", "utterances"}}]
- "topics": short topic names (2-4 words)
- "closed": earlier commitments (OPEN COMMITMENTS below) this part says are done:
  [{{"commitment_id", "utterances"}}]
Only what the transcript supports. Never invent people, dates or tasks.
{{"actions": [{{"task", "owner", "previous_owner", "due", "due_text", "utterances"}}], "decisions": [],
"topics": [], "closed": []}}"""


def extract(part: dict, config) -> dict:
    """One part of the transcript. An unusable answer is retried; if it stays unusable the part
    is reported as failed (permanent) and the merge applies the partial-failure rule."""
    run = env(config)
    lines = "\n".join(f"{u['id']} [{u['speaker']}]: {u['text']}" for u in part["lines"])
    earlier = "\n".join(f"C:{c['id']} ({c['owner']}): {c['text']}" for c in part["open_elsewhere"]) or "(none)"
    system = EXTRACT.format(held_on=part["held_on"] or "an unknown date", people=", ".join(part["people"]))
    last = None
    for _ in range(3):
        try:
            data = run.ask_json("meeting.extract", system, f"OPEN COMMITMENTS:\n{earlier}\n\nTRANSCRIPT:\n{lines}")
            if not isinstance(data.get("actions", []), list):
                raise BadStepOutput("actions is not a list")
            run.progress(f"read part {part['part']}", part=part["part"])
            return {"parts": [{"part": part["part"], "failed": False, **{k: data.get(k) or [] for k in
                                                                       ("actions", "decisions", "topics", "closed")}}]}
        except BadStepOutput as err:
            last = err
    return {"parts": [{"part": part["part"], "failed": True, "error": str(last)}]}


def _sources(ids, by_id: dict) -> list[dict]:
    out = []
    for uid in ids or []:
        u = by_id.get(str(uid).strip())
        if u and all(s["utterance"] != u["id"] for s in out):
            out.append({"utterance": u["id"], "speaker": u["speaker"], "quote": u["text"][:300]})
    return out


def merge(state: MeetingState, config) -> dict:
    run = env(config)
    s = run.settings
    by_id = {u["id"]: u for u in state["utterances"]}
    people = state["people"]
    if state.get("revisions"):                       # after a revision: the revised lists are the input
        raw_actions, raw_decisions = state.get("actions", []), state.get("decisions", [])
        topics, closed, missing = state.get("topics", []), state.get("closed", []), state.get("missing", [])
    else:
        ok, missing = branch_rule(state["parts"], "part", s.run_min_branch_success)
        ok.sort(key=lambda p: p["part"])
        raw_actions = [a for p in ok for a in p["actions"] if isinstance(a, dict)]
        raw_decisions = [d for p in ok for d in p["decisions"] if isinstance(d, dict)]
        topics = list(dict.fromkeys(str(t).strip().lower() for p in ok for t in p["topics"] if str(t).strip()))
        closed = [c for p in ok for c in p["closed"] if isinstance(c, dict)]
    actions: list[dict] = []
    for a in raw_actions:
        task = str(a.get("task") or "").strip()
        sources = a.get("sources") or _sources(a.get("utterances"), by_id)
        sources = [x for x in sources if x.get("utterance") in by_id]
        if not task or not sources:
            continue                                  # nothing in the transcript supports it
        owner = normalise_owner(a.get("owner"), people, s.user_name, s.user_aliases)
        previous = normalise_owner(a.get("previous_owner"), people, s.user_name, s.user_aliases) \
            if a.get("previous_owner") else None
        item = {"task": task, "owner": owner, "due": _due(a.get("due")), "due_text": str(a.get("due_text") or ""),
                "sources": sources, "changes": list(a.get("changes") or [])}
        if previous and previous not in ("unclear", owner):
            item["changes"].append(f"owner: {previous} -> {owner} (at {sources[-1]['utterance']})")
        same = next((x for x in actions if similar(x["task"], task) >= 0.5), None)
        if same is None:
            actions.append(item)
            continue
        # mentioned again (e.g. in the overlap, or later in the meeting): the later mention wins
        if owner != "unclear" and owner != same["owner"]:
            if same["owner"] != "unclear":
                same["changes"].append(f"owner: {same['owner']} -> {owner} (at {sources[-1]['utterance']})")
            same["owner"] = owner
        same["due"] = item["due"] or same["due"]
        same["due_text"] = item["due_text"] or same["due_text"]
        same["sources"] += [x for x in sources if x not in same["sources"]]
        same["changes"] += [c for c in item["changes"] if c not in same["changes"]]
    decisions = []
    for d in raw_decisions:
        sources = d.get("sources") or _sources(d.get("utterances"), by_id)
        if d.get("text") and sources and not any(similar(x["text"], d["text"]) >= 0.6 for x in decisions):
            decisions.append({"text": str(d["text"]), "sources": sources})
    known = {c["id"] for c in state.get("open_elsewhere", [])}
    closed = [{"commitment_id": str(c.get("commitment_id", "")).removeprefix("C:"),
               "sources": c.get("sources") or _sources(c.get("utterances"), by_id)} for c in closed]
    closed = [c for c in closed if c["commitment_id"] in known and c["sources"]]
    return {"actions": actions, "decisions": decisions, "topics": topics[:20], "closed": closed, "missing": missing}


REVIEW = """\
You check the action list made from a meeting transcript against the transcript.
Look for: promises that are missing (also vague ones like "I'll sort that"), wrong owners (who
finally took it on), wrong dates, actions the transcript does not support.
Also write a 3-5 sentence "summary" of the meeting.
{"summary": "...", "ok": true|false, "problems": ["..."]}"""

REVISE = """\
Correct the meeting's action list and decisions using the problems found. Keep each item's
"utterances" (ids like U12) pointing at where it was said. Same JSON shape as given:
{"actions": [{"task", "owner", "previous_owner", "due", "due_text", "utterances"}],
"decisions": [{"text", "utterances"}]}"""


def _listing(state) -> str:
    lines = "\n".join(f"{u['id']} [{u['speaker']}]: {u['text']}" for u in state["utterances"][:400])
    acts = [{"task": a["task"], "owner": a["owner"], "due": a["due"], "due_text": a["due_text"],
             "utterances": [x["utterance"] for x in a["sources"]]} for a in state.get("actions", [])]
    decs = [{"text": d["text"], "utterances": [x["utterance"] for x in d["sources"]]}
            for d in state.get("decisions", [])]
    return f"TRANSCRIPT:\n{lines}\n\nACTIONS:\n{json.dumps(acts)}\n\nDECISIONS:\n{json.dumps(decs)}"


def review(state: MeetingState, config) -> dict:
    run = env(config)
    data = run.ask_json("meeting.review", REVIEW, _listing(state))
    problems = [str(p) for p in data.get("problems") or [] if str(p).strip()]
    ok = bool(data.get("ok", not problems)) and not problems
    run.progress("checked the actions" + ("" if ok else f": {len(problems)} problem(s)"))
    return {"summary": str(data.get("summary") or state.get("summary") or ""), "problems": [] if ok else problems}


def after_review(state: MeetingState, config) -> str:
    if state.get("problems") and state.get("revisions", 0) < env(config).settings.run_max_revisions:
        return "revise"
    return "commit"


def revise(state: MeetingState, config) -> dict:
    run = env(config)
    data = run.ask_json("meeting.revise", REVISE, _listing(state) + "\n\nPROBLEMS:\n- " + "\n- ".join(state["problems"]))
    if not isinstance(data.get("actions"), list):
        raise BadStepOutput("the revision has no action list")
    return {"actions": data["actions"], "decisions": data.get("decisions") or [], "revisions": state["revisions"] + 1}


def _due_at(day: str | None, zone: str) -> datetime | None:
    if not day:
        return None
    return datetime.combine(date.fromisoformat(day), time(17, 0), ZoneInfo(zone))


def commit(state: MeetingState, config) -> dict:
    """Save the meeting, its commitments and the user's follow-up tasks. Safe to run twice."""
    run = env(config)
    s = run.settings
    now = utc_now()
    plan = {"tasks_created": [], "tasks_updated": [], "commitments_new": 0, "commitments_updated": 0,
            "closed_earlier": [], "dry_run": run.dry_run}
    with run.ctx.unit_of_work() as svc:
        session = svc.store.session
        meeting = session.get(MeetingRow, state["meeting_id"])
        if not run.dry_run:
            if meeting is None:
                meeting = MeetingRow(id=state["meeting_id"], title=state["title"], created_at=now, updated_at=now)
                session.add(meeting)
            meeting.title, meeting.held_on, meeting.run_id = state["title"], state.get("held_on") or None, run.run_id
            meeting.summary, meeting.topics, meeting.people = state.get("summary", ""), state["topics"], state["people"]
            meeting.updated_at = now
            session.flush()
        existing = list(session.scalars(select(CommitmentRow).where(CommitmentRow.meeting_id == state["meeting_id"])))
        for a in state["actions"]:
            match = max(existing, key=lambda c: similar(c.text, a["task"]), default=None)
            if match is not None and similar(match.text, a["task"]) < 0.5:
                match = None
            mine = a["owner"] in (s.user_name or "\0", "unclear")
            if match is None:
                plan["commitments_new"] += 1
                row = CommitmentRow(id=uuid.uuid4().hex[:12], meeting_id=state["meeting_id"], owner=a["owner"],
                                    text=a["task"], due=_due_at(a["due"], s.timezone), due_text=a["due_text"],
                                    status="open", sources=a["sources"], changes=a["changes"],
                                    created_at=now, updated_at=now)
                if not run.dry_run:
                    session.add(row)
                    existing.append(row)
            else:
                plan["commitments_updated"] += 1
                row = match
                if not run.dry_run:
                    if row.owner != a["owner"]:
                        row.changes = [*row.changes, f"owner: {row.owner} -> {a['owner']} (re-analysed {now:%Y-%m-%d})"]
                    row.owner, row.due_text = a["owner"], a["due_text"] or row.due_text
                    row.due = _due_at(a["due"], s.timezone) or row.due
                    row.sources = a["sources"]
                    row.changes = list(dict.fromkeys([*row.changes, *a["changes"]]))
                    row.updated_at = now
            a["commitment_id"] = row.id
            if mine and not row.task_id:
                title = a["task"] if a["owner"] != "unclear" else f"Find out who will: {a['task']}"
                first = a["sources"][0]
                notes = (f"From the meeting '{state['title']}' ({state.get('held_on') or 'no date'}). "
                         f"{first['speaker']} said ({first['utterance']}): \"{first['quote']}\"")
                if not a["due"]:
                    notes += "\nNo date was given" + (f" ('{a['due_text']}')" if a["due_text"] else "") + "."
                plan["tasks_created"].append(title)
                if not run.dry_run:
                    task = svc.tasks.create(title, due=_due_at(a["due"], s.timezone), notes=notes,
                                            actor=f"run:{run.run_id}")
                    row.task_id = task.id
                    a["task_id"] = task.id
            elif row.task_id:
                a["task_id"] = row.task_id
        for c in state.get("closed", []):
            row = session.get(CommitmentRow, c["commitment_id"])
            if row is None or row.status != "open":
                continue
            plan["closed_earlier"].append({"commitment_id": row.id, "owner": row.owner, "text": row.text})
            if not run.dry_run:
                row.status, row.closed_at = "done", now
                row.closed_by = f"said to be done in '{state['title']}' at {c['sources'][0]['utterance']}"
                if row.task_id:
                    _complete_task(svc, row.task_id, run.run_id)
        session.flush()
    run.progress(f"{len(plan['tasks_created'])} task(s) for you, {plan['commitments_new']} new commitment(s)"
                 + (" (dry run: nothing saved)" if run.dry_run else ""))
    return {"outcome": plan, "actions": state["actions"]}


def _complete_task(svc, task_id: str, run_id: str) -> None:
    try:
        task = svc.tasks.get(task_id)
    except NotFoundError:
        return
    if task.status is TaskStatus.OPEN:
        svc.tasks.update(task_id, {"status": TaskStatus.DONE}, task.version, actor=f"run:{run_id}")


def trends(state: MeetingState, config) -> dict:
    run = env(config)
    with run.ctx.unit_of_work() as svc:
        sync_commitments(svc)
        return {"trends": meeting_trends(svc.store.session)}


# ---- following commitments, trends --------------------------------------------------------------

def sync_commitments(svc) -> int:
    """A commitment whose task the user completed (or deleted) is closed too."""
    closed = 0
    for row in svc.store.session.scalars(select(CommitmentRow).where(CommitmentRow.status == "open",
                                                                    CommitmentRow.task_id.is_not(None))):
        try:
            task = svc.tasks.get(row.task_id)
            done = task.status is TaskStatus.DONE
        except NotFoundError:
            done = True
        if done:
            row.status, row.closed_at, row.closed_by = "done", utc_now(), "its task was completed"
            closed += 1
    return closed


def meeting_trends(session, now: datetime | None = None) -> dict:
    now = now or utc_now()
    meetings = list(session.scalars(select(MeetingRow).order_by(MeetingRow.held_on, MeetingRow.created_at)))
    commitments = list(session.scalars(select(CommitmentRow)))
    topic_meetings: dict[str, list[str]] = {}
    for m in meetings:
        for t in m.topics:
            topic_meetings.setdefault(t, []).append(m.held_on or m.created_at.date().isoformat())
    recurring = sorted(([t, d] for t, d in topic_meetings.items() if len(d) > 1), key=lambda x: (-len(x[1]), x[0]))
    people: dict[str, dict] = {}
    slipping = []
    for c in commitments:
        p = people.setdefault(c.owner, {"made": 0, "done": 0, "open": 0, "overdue": 0, "no_date": 0})
        p["made"] += 1
        if c.status == "done":
            p["done"] += 1
            continue
        if c.status != "open":
            continue
        p["open"] += 1
        age = (now - c.created_at).days
        if c.due and c.due < now:
            p["overdue"] += 1
            slipping.append({"id": c.id, "owner": c.owner, "text": c.text, "why": f"overdue since {c.due:%Y-%m-%d}"})
        elif not c.due:
            p["no_date"] += 1
            if age >= 14:
                said = f" (said: '{c.due_text}')" if c.due_text else ""
                slipping.append({"id": c.id, "owner": c.owner, "text": c.text,
                                 "why": f"no date{said}, open {age} days"})
    for p in people.values():
        p["kept_rate"] = round(p["done"] / p["made"], 2) if p["made"] else None
    return {"meetings": len(meetings),
            "recurring_topics": [{"topic": t, "meetings": len(d), "dates": d} for t, d in recurring[:15]],
            "people": dict(sorted(people.items())), "slipping": slipping[:30]}


# ---- the definition ------------------------------------------------------------------------------

def build() -> StateGraph:
    g = StateGraph(MeetingState)
    g.add_node("parse", parse)
    g.add_node("extract", extract, retry_policy=MODEL_STEP_RETRY)
    g.add_node("merge", merge)
    g.add_node("review", review, retry_policy=MODEL_STEP_RETRY)
    g.add_node("revise", revise, retry_policy=MODEL_STEP_RETRY)
    g.add_node("commit", commit)
    g.add_node("trends", trends)
    g.add_edge(START, "parse")
    g.add_conditional_edges("parse", to_parts, ["extract"])
    g.add_edge("extract", "merge")
    g.add_edge("merge", "review")
    g.add_conditional_edges("review", after_review, ["revise", "commit"])
    g.add_edge("revise", "merge")
    g.add_edge("commit", "trends")
    g.add_edge("trends", END)
    return g


def prepare(data: dict, settings) -> tuple[dict, str]:
    transcript = str(data.get("transcript") or "")
    if len(transcript.strip()) < 20:
        raise DataError("give the meeting transcript ('transcript')")
    if len(transcript) > 400_000:
        raise DataError("the transcript is too long (400,000 characters at most)")
    held_on = str(data.get("held_on") or "")
    if held_on:
        try:
            held_on = date.fromisoformat(held_on).isoformat()
        except ValueError:
            raise DataError("held_on must be a date like 2026-12-15") from None
    title = str(data.get("title") or "").strip() or f"Meeting {held_on or meeting_id_of(transcript)[:6]}"
    return {"transcript": transcript, "title": title, "held_on": held_on, "parts": []}, title


def result(state: dict) -> dict:
    s_actions = state.get("actions", [])
    return {"meeting_id": state.get("meeting_id"), "title": state.get("title"), "held_on": state.get("held_on"),
            "summary": state.get("summary", ""), "people": state.get("people", []),
            "decisions": state.get("decisions", []), "actions": s_actions,
            "unclear_owner": [a["task"] for a in s_actions if a["owner"] == "unclear"],
            "no_date": [a["task"] for a in s_actions if not a["due"]],
            "topics": state.get("topics", []), **state.get("outcome", {}),
            "trends": state.get("trends", {}), "partial": bool(state.get("missing")),
            "missing": state.get("missing", []), "unresolved_problems": state.get("problems", []),
            "revisions": state.get("revisions", 0)}


define(RunDefinition("meeting", build, prepare, result,
                     "transcript -> summary, decisions, actions with owners and sources, tasks, commitments, trends"))


# ---- reading meetings and commitments (API and CLI) ------------------------------------------------

def commitment_out(c: CommitmentRow) -> dict:
    return {"id": c.id, "meeting_id": c.meeting_id, "owner": c.owner, "text": c.text, "due": c.due,
            "due_text": c.due_text, "status": c.status, "task_id": c.task_id, "sources": c.sources,
            "changes": c.changes, "created_at": c.created_at, "closed_at": c.closed_at, "closed_by": c.closed_by}


def list_meetings(ctx) -> list[dict]:
    with ctx.unit_of_work() as svc:
        rows = svc.store.session.scalars(select(MeetingRow).order_by(MeetingRow.held_on.desc(),
                                                                     MeetingRow.created_at.desc()))
        return [{"id": m.id, "title": m.title, "held_on": m.held_on, "run_id": m.run_id, "summary": m.summary,
                 "topics": m.topics, "people": m.people} for m in rows]


def get_meeting(ctx, meeting_id: str) -> dict:
    with ctx.unit_of_work() as svc:
        m = svc.store.session.get(MeetingRow, meeting_id)
        if m is None:
            raise NotFoundError(f"no meeting {meeting_id}")
        found = svc.store.session.scalars(select(CommitmentRow).where(CommitmentRow.meeting_id == meeting_id))
        return {"id": m.id, "title": m.title, "held_on": m.held_on, "run_id": m.run_id, "summary": m.summary,
                "topics": m.topics, "people": m.people, "commitments": [commitment_out(c) for c in found]}


def list_commitments(ctx, status: str | None = "open", owner: str | None = None) -> list[dict]:
    with ctx.unit_of_work() as svc:
        sync_commitments(svc)
        query = select(CommitmentRow).order_by(CommitmentRow.due.is_(None), CommitmentRow.due, CommitmentRow.created_at)
        if status:
            query = query.where(CommitmentRow.status == status)
        if owner:
            query = query.where(CommitmentRow.owner == owner)
        return [commitment_out(c) for c in svc.store.session.scalars(query)]


def close_commitment(ctx, commitment_id: str, note: str = "", status: str = "done") -> dict:
    if status not in ("done", "dropped"):
        raise DataError("status must be 'done' or 'dropped'")
    with ctx.unit_of_work() as svc:
        row = svc.store.session.get(CommitmentRow, commitment_id)
        if row is None:
            raise NotFoundError(f"no commitment {commitment_id}")
        if row.status == "open":
            row.status, row.closed_at = status, utc_now()
            row.closed_by = "closed by the user" + (f": {note}" if note else "")
            if row.task_id and status == "done":
                _complete_task(svc, row.task_id, "user")
        svc.store.session.flush()
        return commitment_out(row)



def run_commitments_review(job) -> dict:
    """Daily: close commitments whose task is done; announce the ones that are slipping,
    so promises made in meetings are not forgotten next month."""
    with job.app.unit_of_work() as svc:
        closed = sync_commitments(svc)
        report = meeting_trends(svc.store.session)
        for item in report["slipping"]:
            svc.notify("commitment.slipping", item)
    for item in report["slipping"]:
        job.app.feed.publish("commitments", item)
    return {"closed": closed, "slipping": len(report["slipping"])}


register(JobKind("commitments.review", run_commitments_review, priority=3, max_running=1, missed="merge",
                 missed_why="one review covers all the missed days"))
