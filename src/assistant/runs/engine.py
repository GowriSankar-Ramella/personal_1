"""Multi-step runs: LangGraph processes that survive interruption and can be examined,
resumed, replayed, branched and compared.

    run = ctx.runs.start("meeting", {"transcript": "...", "title": "Weekly"})   # -> queued, as an M4 job
    ctx.runs.steps(run["id"])          every step, with what it changed (LangGraph checkpoints)
    ctx.runs.resume(run["id"])         continue a failed / cancelled / interrupted run where it stopped
    ctx.runs.replay(run["id"], step)   run again from a step, as a NEW run (a dry run: nothing is created)
    ctx.runs.branch(run["id"], step, {"template": "workshop"})   same, with the state changed first
    ctx.runs.compare(a, b)             the two results side by side

How a run is kept safe:
  * Each run is one LangGraph THREAD in <data>/flows/checkpoints.sqlite. Every step is saved
    the moment it finishes (durability "sync"), including each finished branch of a parallel step.
  * The run is executed by a job ("run.execute"). If the service stops, the job's lease runs out,
    M4 starts it again, and LangGraph continues from the thread's latest step: finished steps
    (and finished parallel branches) are NOT done again.
  * A replay or branch copies the chosen step into a new thread, so the original stays untouched
    and both can be compared.

Failures (one rule for every kind of run):
  temporary  (model service unavailable after its retries, timeouts)  -> the job is retried later
             with growing waits (M4); finished work is kept. After job_max_attempts: failed.
  permanent  (bad input, unusable model output after retries, no API key, a rule broken)
             -> failed at once, with the reason. Fix the cause, then `resume`.
  parallel   a branch that fails PERMANENTLY is dropped; the run carries on if at least
             run_min_branch_success of the branches succeeded, and says what is missing
             (result "partial"); otherwise the run fails. A TEMPORARY failure in a branch pauses
             the whole run (above): only that branch is redone when it resumes.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from typing import Callable

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.errors import GraphRecursionError
from langgraph.types import RetryPolicy
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from assistant.config import MissingApiKeyError
from assistant.domain import utc_now
from assistant.jobs import JobCancelled, JobKind, PermanentJobError, register
from assistant.llm.errors import LLMExhaustedError, LLMRequestError
from assistant.models import RunRow
from assistant.repository import DataError, NotFoundError
from assistant.store import open_store

log = logging.getLogger("assistant.runs")


# ---- errors a step can raise ------------------------------------------------------------

class StepFailed(Exception):
    """Permanent: retrying will not help (bad input, a rule that cannot be met)."""


class TemporaryStepError(Exception):
    """Temporary: try again later."""


class BadStepOutput(Exception):
    """The model's answer could not be used (not JSON, missing fields). Retried by the step."""


TEMPORARY = (LLMExhaustedError, TemporaryStepError, TimeoutError, ConnectionError)
PERMANENT = (StepFailed, BadStepOutput, LLMRequestError, MissingApiKeyError, GraphRecursionError,
             ValidationError, DataError)
# A step asking the model for JSON tries up to 3 times when the answer is unusable.
MODEL_STEP_RETRY = RetryPolicy(max_attempts=3, initial_interval=0.05, backoff_factor=2.0, jitter=False,
                               retry_on=BadStepOutput)


# ---- what each kind of run provides -----------------------------------------------------

@dataclass(frozen=True)
class RunDefinition:
    kind: str                                   # "meeting" / "presentation" / "email"
    build: Callable                             # () -> StateGraph (not compiled)
    prepare: Callable                           # (input dict, settings) -> (initial state, title)
    result: Callable                            # (final state) -> result dict
    describe: str = ""


DEFINITIONS: dict[str, RunDefinition] = {}


def define(definition: RunDefinition) -> RunDefinition:
    DEFINITIONS[definition.kind] = definition
    return definition


# ---- what a step can reach ---------------------------------------------------------------
# The app context is not part of the saved state (it can't be saved); steps find it by run id.

_LIVE: dict[str, "RunEnv"] = {}


@dataclass
class RunEnv:
    ctx: object
    run_id: str
    kind: str
    options: dict

    @property
    def settings(self):
        return self.ctx.settings

    @property
    def dry_run(self) -> bool:
        return bool(self.options.get("dry_run"))

    def progress(self, message: str, **data) -> None:
        self.ctx.feed.publish("runs", {"run_id": self.run_id, "kind": self.kind, "status": "running",
                                       "message": message, **data})

    def ask_json(self, task: str, system: str, user: str) -> dict:
        """One model call that must answer with a JSON object. Unusable answers raise
        BadStepOutput (the step retries); model-service trouble raises the gateway's errors."""
        from assistant.agents.prompts import prompt_version_of
        system = f"TASK: {task}\n" + system + "\nReply with ONE JSON object only, no other text."
        model = self.options.get("model")             # a variant may ask for a specific model
        result = self.ctx.gateway.invoke([SystemMessage(system), HumanMessage(user)], assistant=self.kind,
                                         requested_model=model, prompt_version=prompt_version_of(system),
                                         meta={"flow_run": self.run_id, "task": task})
        data = parse_json(result.message.content)
        if not isinstance(data, dict):
            raise BadStepOutput(f"{task}: the model's answer was not a JSON object")
        return data


def env(config) -> RunEnv:
    run_id = config["configurable"]["run_id"]
    try:
        return _LIVE[run_id]
    except KeyError:
        raise TemporaryStepError(f"run {run_id} is not active in this process") from None


def parse_json(content) -> dict | list | None:
    text_ = content if isinstance(content, str) else " ".join(
        p.get("text", "") for p in content if isinstance(p, dict))
    text_ = re.sub(r"^```(?:json)?\s*|\s*```$", "", text_.strip())
    for candidate in (text_, (re.search(r"\{.*\}", text_, re.S) or [None])[0]):
        if candidate:
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                continue
    return None


def branch_rule(results: list[dict], what: str, min_success: float) -> tuple[list[dict], list[str]]:
    """The partial-failure rule for a parallel step. results: [{"failed": bool, "error": str, ...}]"""
    ok = [r for r in results if not r.get("failed")]
    missing = [f"{what} {r.get('part')}: {r.get('error')}" for r in results if r.get("failed")]
    if results and len(ok) / len(results) < min_success:
        raise StepFailed(f"only {len(ok)} of {len(results)} {what}s succeeded (need "
                         f"{min_success:.0%}): " + "; ".join(missing[:5]))
    return ok, missing


def input_hash(kind: str, data: dict) -> str:
    return hashlib.sha256(f"{kind}:{json.dumps(data, sort_keys=True, default=str)}".encode()).hexdigest()


# ---- the service ------------------------------------------------------------------------

ACTIVE = ("queued", "running", "waiting")


class RunService:
    def __init__(self, ctx):
        self.ctx = ctx
        self._saver = None
        self._graphs: dict[str, object] = {}
        self._lock = threading.Lock()

    # -- LangGraph plumbing --

    def saver(self):
        from langgraph.checkpoint.sqlite import SqliteSaver
        with self._lock:
            if self._saver is None:
                path = self.ctx.settings.flows_dir / "checkpoints.sqlite"
                path.parent.mkdir(parents=True, exist_ok=True)
                con = sqlite3.connect(str(path), check_same_thread=False)
                con.execute("PRAGMA journal_mode=WAL")
                con.execute("PRAGMA busy_timeout=5000")
                self._saver = SqliteSaver(con)
            return self._saver

    def graph(self, kind: str):
        if kind not in self._graphs:
            self._graphs[kind] = DEFINITIONS[kind].build().compile(checkpointer=self.saver())
        return self._graphs[kind]

    def close(self) -> None:
        with self._lock:
            if self._saver is not None:
                self._saver.conn.close()
                self._saver = None
                self._graphs.clear()

    @staticmethod
    def _thread(run_id: str, checkpoint_id: str | None = None) -> dict:
        configurable = {"thread_id": run_id, "checkpoint_ns": "", "run_id": run_id}
        if checkpoint_id:
            configurable["checkpoint_id"] = checkpoint_id
        return {"configurable": configurable}

    # -- reading --

    def _row(self, session, run_id: str) -> RunRow:
        row = session.get(RunRow, run_id)
        if row is None:
            raise NotFoundError(f"no run {run_id}")
        return row

    @staticmethod
    def as_dict(row: RunRow, full: bool = True) -> dict:
        out = {"id": row.id, "kind": row.kind, "title": row.title, "status": row.status, "options": row.options,
               "parent_run_id": row.parent_run_id, "fork_step": row.fork_checkpoint_id,
               "error": row.error, "error_kind": row.error_kind, "job_id": row.job_id,
               "cost_usd": round(row.cost_usd, 6), "created_at": row.created_at, "started_at": row.started_at,
               "finished_at": row.finished_at}
        if full:
            out["input"] = row.input
            out["result"] = row.result
        return out

    def get(self, run_id: str) -> dict:
        with Session(self.ctx.engine) as session:
            return self.as_dict(self._row(session, run_id))

    def list(self, kind: str | None = None, status: str | None = None, limit: int = 50) -> list[dict]:
        with Session(self.ctx.engine) as session:
            query = select(RunRow).order_by(RunRow.created_at.desc()).limit(limit)
            if kind:
                query = query.where(RunRow.kind == kind)
            if status:
                query = query.where(RunRow.status == status)
            return [self.as_dict(r, full=False) for r in session.scalars(query)]

    # -- starting --

    def start(self, kind: str, data: dict, force: bool = False, options: dict | None = None) -> dict:
        """Queue a run. The same input again (e.g. Omar pasting the transcript twice) returns the
        existing run instead of starting a second one, unless force=True."""
        if kind not in DEFINITIONS:
            raise NotFoundError(f"no kind of run '{kind}'; choose from {', '.join(sorted(DEFINITIONS))}")
        _, title = DEFINITIONS[kind].prepare(data, self.ctx.settings)      # checks the input now (400 if bad)
        digest = input_hash(kind, data)
        with open_store(self.ctx.engine) as store:
            session = store.session
            if not force:
                same = session.scalars(select(RunRow).where(
                    RunRow.kind == kind, RunRow.input_hash == digest, RunRow.parent_run_id.is_(None),
                    RunRow.status.in_((*ACTIVE, "done"))).order_by(RunRow.created_at.desc())).first()
                if same is not None:
                    return {"run": self.as_dict(same), "duplicate": True,
                            "message": f"this {kind} was already {'analysed' if same.status == 'done' else 'started'}"
                                       f" (run {same.id}); nothing was created twice. Use force to run it again."}
            row = self._new_row(session, kind, title, data, digest, options or {})
            return {"run": self.as_dict(row), "duplicate": False}

    def _new_row(self, session, kind, title, data, digest, options, parent=None, fork=None) -> RunRow:
        run_id = uuid.uuid4().hex[:16]
        row = RunRow(id=run_id, kind=kind, title=title, status="queued", input=data, input_hash=digest,
                     options=options, thread_id=run_id, parent_run_id=parent, fork_checkpoint_id=fork,
                     created_at=utc_now())
        session.add(row)
        session.flush()
        job = self.ctx.queue.enqueue(session, "run.execute", {"run_id": run_id}, dedupe_key=f"run:{run_id}")
        row.job_id = job.id
        return row

    # -- examining --

    def steps(self, run_id: str) -> list[dict]:
        """Every saved step of the run, oldest first: which step ran, what it changed, what comes next."""
        row_kind = self.get(run_id)["kind"]
        graph = self.graph(row_kind)
        history = list(graph.get_state_history(self._thread(run_id)))[::-1]
        out = []
        previous: dict = {}
        for n, snap in enumerate(history):
            values = snap.values or {}
            changed = sorted(k for k in values if values.get(k) != previous.get(k))
            out.append({"n": n, "step_id": snap.config["configurable"]["checkpoint_id"],
                        "ran": list(history[n - 1].next) if n else ["(start)"],
                        "next": list(snap.next), "source": snap.metadata.get("source"),
                        "at": snap.created_at, "changed": changed,
                        "preview": {k: _preview(values[k]) for k in changed}})
            previous = values
        return out

    def step_state(self, run_id: str, step_id: str) -> dict:
        kind = self.get(run_id)["kind"]
        snap = self.graph(kind).get_state(self._thread(run_id, step_id))
        if not snap.values and not snap.next:
            raise NotFoundError(f"run {run_id} has no step {step_id}")
        return {"step_id": step_id, "next": list(snap.next), "values": snap.values}

    # -- controlling --

    def cancel(self, run_id: str) -> dict:
        with open_store(self.ctx.engine) as store:
            row = self._row(store.session, run_id)
            job_id = row.job_id
            if row.status == "queued":
                row.status, row.error = "cancelled", "cancelled before it started"
        if job_id:
            try:
                self.ctx.queue.cancel(job_id)
            except DataError:
                pass
        return self.get(run_id)

    def resume(self, run_id: str) -> dict:
        """Continue from the last saved step (after a failure, a cancel or a crash)."""
        with open_store(self.ctx.engine) as store:
            row = self._row(store.session, run_id)
            if row.status == "done":
                raise DataError(f"run {run_id} is already done; use replay to run it again")
            if row.status in ("queued", "running"):
                return self.as_dict(row)
            row.status, row.error, row.error_kind = "queued", "", None
            job = self.ctx.queue.enqueue(store.session, "run.execute", {"run_id": run_id},
                                         dedupe_key=f"run:{run_id}", reason="resumed by the user")
            row.job_id = job.id
            return self.as_dict(row)

    def _copy_step(self, source: RunRow, step_id: str | None, new_run_id: str) -> str:
        """Copy one saved step of `source` into the thread of a new run. Returns the step id."""
        saver = self.saver()
        if step_id is None:                          # from the very beginning: the first saved step
            history = list(self.graph(source.kind).get_state_history(self._thread(source.thread_id)))
            if not history:
                raise DataError(f"run {source.id} has no saved steps yet")
            step_id = history[-1].config["configurable"]["checkpoint_id"]
        found = saver.get_tuple(self._thread(source.thread_id, step_id))
        if found is None:
            raise NotFoundError(f"run {source.id} has no step {step_id}")
        target = {"configurable": {"thread_id": new_run_id, "checkpoint_ns": ""}}
        saver.put(target, found.checkpoint, {**found.metadata, "source": "fork",
                                             "forked_from": f"{source.id}/{step_id}"},
                  found.checkpoint["channel_versions"])
        return step_id

    def replay(self, run_id: str, step_id: str | None = None, options: dict | None = None,
               changes: dict | None = None) -> dict:
        """Run again from a step as a NEW run. Replays are dry runs by default: steps that would
        change the user's data (create tasks, ...) only say what they WOULD do."""
        with open_store(self.ctx.engine) as store:
            source = self._row(store.session, run_id)
            opts = {**source.options, "dry_run": True, **(options or {})}
            row = self._new_row(store.session, source.kind, f"{'branch' if changes else 'replay'} of "
                                f"{source.title}", source.input, source.input_hash, opts,
                                parent=source.id, fork=step_id)
            new_id = row.id
            row.fork_checkpoint_id = self._copy_step(source, step_id, new_id)
            if changes:                              # a branch: change the state, then carry on
                graph = self.graph(source.kind)
                graph.update_state(self._thread(new_id), changes)
            return self.as_dict(row)

    def branch(self, run_id: str, step_id: str, changes: dict, options: dict | None = None) -> dict:
        if not changes:
            raise DataError("a branch needs changes, e.g. {\"template\": \"workshop\"}")
        return self.replay(run_id, step_id, options, changes)

    def compare(self, a: str, b: str) -> dict:
        """Two runs side by side: for each part of the result, both values and whether they differ."""
        ra, rb = self.get(a), self.get(b)
        left, right = ra.get("result") or {}, rb.get("result") or {}
        rows = []
        for key in sorted(set(left) | set(right)):
            va, vb = left.get(key), right.get(key)
            row = {"part": key, "same": va == vb, "a": va, "b": vb}
            if isinstance(va, list) and isinstance(vb, list):
                sa = {json.dumps(x, sort_keys=True, default=str) for x in va}
                sb = {json.dumps(x, sort_keys=True, default=str) for x in vb}
                row["only_in_a"] = [json.loads(x) for x in sorted(sa - sb)]
                row["only_in_b"] = [json.loads(x) for x in sorted(sb - sa)]
            rows.append(row)
        return {"a": {k: ra[k] for k in ("id", "title", "status", "options", "cost_usd")},
                "b": {k: rb[k] for k in ("id", "title", "status", "options", "cost_usd")},
                "parts": rows, "differences": sum(not r["same"] for r in rows)}

    # -- executing (the "run.execute" job) --

    def _set(self, run_id: str, **values) -> None:
        with Session(self.ctx.engine) as session, session.begin():
            row = session.get(RunRow, run_id)
            for k, v in values.items():
                setattr(row, k, v)

    def _cost(self, run_id: str) -> float:
        with Session(self.ctx.engine) as session:
            return session.execute(text("SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls "
                                        "WHERE json_extract(meta, '$.flow_run') = :r"), {"r": run_id}).scalar() or 0.0

    def execute(self, job) -> dict:
        run_id = job.payload["run_id"]
        with Session(self.ctx.engine) as session:
            row = self._row(session, run_id)
            kind, status, data, options = row.kind, row.status, row.input, dict(row.options)
            title, forked = row.title, row.fork_checkpoint_id
        if status in ("done", "cancelled") and not job.payload.get("force"):
            return {"skipped": f"run is {status}"}
        definition = DEFINITIONS[kind]
        graph = self.graph(kind)
        config = self._thread(run_id) | {"recursion_limit": self.ctx.settings.run_max_steps}
        has_steps = self.saver().get_tuple(self._thread(run_id)) is not None
        initial = None if (has_steps or forked) else definition.prepare(data, self.ctx.settings)[0]
        _LIVE[run_id] = RunEnv(self.ctx, run_id, kind, options)
        self._set(run_id, status="running", started_at=utc_now(), error="", error_kind=None)
        self.ctx.feed.publish("runs", {"run_id": run_id, "kind": kind, "status": "running", "title": title,
                                       "message": "resumed" if has_steps else "started"})
        done_steps = 0
        try:
            for mode, chunk in graph.stream(initial, config, stream_mode=["updates", "checkpoints"],
                                            durability="sync"):
                if mode == "checkpoints":
                    self._set(run_id, head_checkpoint_id=chunk["config"]["configurable"]["checkpoint_id"])
                    continue
                for step in chunk:
                    done_steps += 1
                    self.ctx.feed.publish("runs", {"run_id": run_id, "kind": kind, "status": "running",
                                                   "step": step, "message": f"finished step '{step}'"})
                    job.progress(done_steps, None, f"{kind}: {step}")        # a cancel is noticed here
            values = graph.get_state(self._thread(run_id)).values
            result = definition.result(values)
        except JobCancelled:
            self._finish(run_id, "cancelled", error="cancelled; `resume` continues where it stopped")
            raise
        except TEMPORARY as err:
            last = job.attempt >= job.info.max_attempts
            message = f"{type(err).__name__}: {err}"
            if last:
                self._finish(run_id, "failed", error=f"gave up after {job.attempt} attempts: {message}",
                             error_kind="temporary")
                raise PermanentJobError(message) from err
            self._finish(run_id, "waiting", error=f"will try again later: {message}", error_kind="temporary",
                         finished=False)
            raise
        except PERMANENT as err:
            message = f"{type(err).__name__}: {err}"
            self._finish(run_id, "failed", error=message, error_kind="permanent")
            raise PermanentJobError(message) from err
        finally:
            _LIVE.pop(run_id, None)
        self._finish(run_id, "done", result=result)
        return {"run_id": run_id, "status": "done", "partial": bool(result.get("partial"))}

    def _finish(self, run_id: str, status: str, result: dict | None = None, error: str = "",
                error_kind: str | None = None, finished: bool = True) -> None:
        values = {"status": status, "error": error[:2000], "error_kind": error_kind, "cost_usd": self._cost(run_id)}
        if result is not None:
            values["result"] = result
        if finished:
            values["finished_at"] = utc_now()
        self._set(run_id, **values)
        with Session(self.ctx.engine) as session:
            kind = session.get(RunRow, run_id).kind
        self.ctx.feed.publish("runs", {"run_id": run_id, "kind": kind, "status": status,
                                       **({"error": error[:300]} if error else {})})


def _preview(value, limit: int = 160):
    text_ = json.dumps(value, default=str, ensure_ascii=False)
    return text_ if len(text_) <= limit else text_[:limit] + "…"


def run_execute(job) -> dict:
    return job.app.runs.execute(job)


register(JobKind("run.execute", run_execute, priority=6, max_running=2))
