"""The job queue: background work that survives restarts, stored in SQLite.

    job = queue.enqueue(session, "reminder", {"text": "Call Ravi"}, run_at=monday_7am)
    # ... later, a worker (worker.py) claims it, runs it and records the outcome.

The rules (see docs/M4-design.md for the reasons):
  - Order: highest `priority` first, then the earliest `run_at`, then arrival.
  - A job runs at most once at a time: claiming it is one short write
    transaction (BEGIN IMMEDIATE), so two workers can never take the same job.
  - A running job holds a LEASE (a time it promises to report back by). The
    worker renews it while the job runs. If the app dies, the lease runs out
    and recover() puts the job back in the queue: nothing is silently lost.
  - Failure: retried after 5s, 10s, 20s, ... (doubling, capped), up to
    job_max_attempts. Then it is "dead": kept with its error, announced on the
    feed and to hooks ("job.dead"), and retried only when the user says so.
    A PermanentJobError (e.g. a file that is not what it claims) dies at once:
    retrying cannot fix it.
  - dedupe_key: while a job with that key is waiting or running, enqueueing
    another one returns the existing job instead (the database enforces it).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Literal

from sqlalchemy import event, func, select, update
from sqlalchemy.orm import Session

from assistant.domain import utc_now
from assistant.models import JobRow
from assistant.observability import obs
from assistant.redaction import redact
from assistant.repository import DataError, NotFoundError

LEASE = timedelta(seconds=60)
ACTIVE = ("queued", "running")
FINISHED = ("done", "dead", "cancelled", "dropped")


# ---- errors ----------------------------------------------------------------

class PermanentJobError(Exception):
    """Retrying will not help (bad input). The job goes straight to 'dead'."""


class JobCancelled(Exception):
    """Raised inside a job when the user asked to cancel it."""


class JobStateError(DataError):
    """E.g. retrying a job that is still running."""


# ---- kinds of job ----------------------------------------------------------

MissedRule = Literal["run_late", "merge", "drop"]


@dataclass(frozen=True)
class JobKind:
    """Everything the queue needs to know about one kind of job."""
    name: str
    handler: Callable                # handler(job_context) -> dict | None (the result)
    priority: int = 5                # 9 = the user is waiting for it ... 1 = housekeeping
    max_running: int | None = None   # at most this many at once (None: only the total limit)
    missed: MissedRule = "run_late"  # what to do with scheduled runs missed while the app was off
    missed_why: str = ""             # the reason, in words the user sees


KINDS: dict[str, JobKind] = {}


def register(kind: JobKind) -> JobKind:
    KINDS[kind.name] = kind
    return kind


# ---- "do this after the commit" --------------------------------------------
# Feed updates and waking the worker must only happen once the job is really
# saved. Anything can call after_commit(session, fn); fn runs after COMMIT and
# is forgotten on ROLLBACK.

def after_commit(session: Session, fn: Callable[[], None]) -> None:
    session.info.setdefault("after_commit", []).append(fn)


@event.listens_for(Session, "after_commit")
def _run_after_commit(session):
    for fn in session.info.pop("after_commit", []):
        try:
            fn()
        except Exception:            # a feed problem must never undo or break a commit
            pass


@event.listens_for(Session, "after_rollback")
def _forget_after_rollback(session):
    session.info.pop("after_commit", None)


# ---- what a worker gets ----------------------------------------------------

@dataclass(frozen=True)
class JobInfo:
    """A plain copy of a claimed job (safe to use outside the database session)."""
    id: int
    kind: str
    payload: dict
    attempts: int
    max_attempts: int
    run_at: datetime
    created_at: datetime
    schedule_id: str | None


def job_dict(row: JobRow) -> dict:
    return {"id": row.id, "kind": row.kind, "status": row.status, "priority": row.priority,
            "payload": row.payload, "run_at": row.run_at, "attempts": row.attempts,
            "max_attempts": row.max_attempts, "reason": row.reason, "last_error": row.last_error,
            "result": row.result, "schedule_id": row.schedule_id, "cancel_requested": row.cancel_requested,
            "run_id": row.run_id, "created_at": row.created_at, "started_at": row.started_at,
            "finished_at": row.finished_at}


def backoff(attempt: int, base: float, cap: float) -> float:
    """Seconds to wait after failed attempt number `attempt` (1, 2, 3...): base, 2*base, 4*base..."""
    return min(cap, base * 2 ** (attempt - 1))


# ---- the queue -------------------------------------------------------------

@dataclass
class JobQueue:
    engine: object
    get_settings: Callable
    feed: object = None
    wake: Callable[[], None] = field(default=lambda: None)   # tells the worker "new work"

    def _announce(self, session: Session, row: JobRow) -> None:
        """Publish the job's new state on the feed, once the change is committed."""
        update_ = {"id": row.id, "kind": row.kind, "status": row.status, "reason": row.reason,
                   "attempts": row.attempts}
        if self.feed is not None:
            after_commit(session, lambda: self.feed.publish("jobs", update_))

    # -- adding work --

    def enqueue(self, session: Session, kind: str, payload: dict | None = None, *, priority: int | None = None,
                run_at: datetime | None = None, dedupe_key: str | None = None,
                schedule_id: str | None = None, reason: str = "") -> JobRow:
        """Add a job in the CALLER's transaction: it is saved together with the caller's change, or not at all."""
        if kind not in KINDS:
            raise DataError(f"unknown job kind '{kind}'")
        if dedupe_key:
            existing = session.scalar(select(JobRow).where(JobRow.dedupe_key == dedupe_key,
                                                           JobRow.status.in_(ACTIVE)))
            if existing is not None:
                obs.record("job.merged", details={"job_id": existing.id, "kind": kind})
                return existing
        now = utc_now()
        row = JobRow(kind=kind, payload=payload or {}, priority=priority or KINDS[kind].priority,
                     status="queued", run_at=run_at or now, attempts=0,
                     max_attempts=self.get_settings().job_max_attempts, reason=reason,
                     dedupe_key=dedupe_key, schedule_id=schedule_id, created_at=now)
        session.add(row)
        session.flush()                                  # gives row.id
        obs.record("job.queued", details={"job_id": row.id, "kind": kind, "priority": row.priority,
                                          "run_at": row.run_at.isoformat()})
        self._announce(session, row)
        after_commit(session, self.wake)
        return row

    def add_dropped(self, session: Session, kind: str, reason: str, schedule_id: str | None = None,
                    payload: dict | None = None) -> JobRow:
        """Record work that will NOT be done, and why (so the user can see it)."""
        now = utc_now()
        row = JobRow(kind=kind, payload=payload or {}, priority=KINDS[kind].priority, status="dropped",
                     run_at=now, attempts=0, max_attempts=0, reason=reason, schedule_id=schedule_id,
                     created_at=now, finished_at=now)
        session.add(row)
        session.flush()
        obs.record("job.dropped", details={"job_id": row.id, "kind": kind, "reason": reason})
        self._announce(session, row)
        return row

    # -- taking work (used by worker.py) --

    def claim(self, now: datetime | None = None, exclude_kinds: set[str] = frozenset()) -> JobInfo | None:
        """Take the next due job and mark it running. None if there is nothing to do."""
        now = now or utc_now()
        with Session(self.engine) as session, session.begin():
            query = (select(JobRow).where(JobRow.status == "queued", JobRow.run_at <= now)
                     .order_by(JobRow.priority.desc(), JobRow.run_at, JobRow.id).limit(1))
            if exclude_kinds:
                query = query.where(JobRow.kind.not_in(exclude_kinds))
            row = session.scalar(query)
            if row is None:
                return None
            row.status, row.started_at, row.lease_until = "running", now, now + LEASE
            row.attempts += 1                    # `reason` is kept: e.g. "running late: ..." stays visible
            self._announce(session, row)
            return JobInfo(row.id, row.kind, dict(row.payload), row.attempts, row.max_attempts,
                           row.run_at, row.created_at, row.schedule_id)

    def renew_leases(self, job_ids: list[int], now: datetime | None = None) -> None:
        if not job_ids:
            return
        now = now or utc_now()
        with Session(self.engine) as session, session.begin():
            session.execute(update(JobRow).where(JobRow.id.in_(job_ids), JobRow.status == "running")
                            .values(lease_until=now + LEASE))

    def finish(self, job: JobInfo, result: dict | None, run_id: str | None = None) -> None:
        with Session(self.engine) as session, session.begin():
            row = session.get(JobRow, job.id)
            row.status, row.result, row.finished_at = "done", result, utc_now()
            row.lease_until, row.run_id = None, run_id
            if row.attempts > 1:
                row.reason = f"done on attempt {row.attempts} (earlier attempts failed: {row.last_error})"
            self._announce(session, row)

    def mark_cancelled(self, job: JobInfo, run_id: str | None = None) -> None:
        with Session(self.engine) as session, session.begin():
            row = session.get(JobRow, job.id)
            row.status, row.finished_at, row.lease_until, row.run_id = "cancelled", utc_now(), None, run_id
            row.reason = "cancelled by the user while running"
            self._announce(session, row)

    def fail(self, job: JobInfo, error: Exception, run_id: str | None = None,
             now: datetime | None = None) -> str:
        """Record a failed attempt. Returns the new status: 'queued' (will retry) or 'dead'."""
        now = now or utc_now()
        settings = self.get_settings()
        message = redact(f"{type(error).__name__}: {error}")[:500]
        with Session(self.engine) as session, session.begin():
            row = session.get(JobRow, job.id)
            row.last_error, row.lease_until, row.run_id = message, None, run_id
            if isinstance(error, PermanentJobError) or row.attempts >= row.max_attempts:
                row.status, row.finished_at = "dead", now
                row.reason = (f"gave up: {message}" if isinstance(error, PermanentJobError)
                              else f"gave up after {row.attempts} attempts; last error: {message}")
                obs.record("job.dead", status="error", details={"job_id": row.id, "kind": row.kind,
                                                                "attempts": row.attempts})
                self._tell_hooks_dead(session, row)
            else:
                delay = backoff(row.attempts, settings.job_retry_base_seconds, settings.job_retry_max_seconds)
                row.status, row.run_at = "queued", now + timedelta(seconds=delay)
                row.reason = (f"attempt {row.attempts} of {row.max_attempts} failed ({message}); "
                              f"retrying in {delay:g}s")
                obs.record("job.retry", status="error", details={"job_id": row.id, "kind": row.kind,
                                                                 "attempt": row.attempts, "delay_s": delay})
            self._announce(session, row)
            return row.status

    def _tell_hooks_dead(self, session: Session, row: JobRow) -> None:
        if row.kind == "hook.deliver":          # a dead hook delivery must not start another hook delivery
            return
        from assistant.hooks import Change, enqueue_hook_jobs
        enqueue_hook_jobs(self, session, [Change("job.dead", {"id": str(row.id), "kind": row.kind,
                                                              "reason": row.reason})])

    def recover(self, now: datetime | None = None) -> int:
        """Put back jobs whose worker vanished (crash, power cut, killed app). Returns how many."""
        now = now or utc_now()
        with Session(self.engine) as session, session.begin():
            rows = session.scalars(select(JobRow).where(JobRow.status == "running", JobRow.lease_until < now)).all()
            for row in rows:
                if row.attempts >= row.max_attempts:
                    row.status, row.finished_at = "dead", now
                    row.reason = f"interrupted {row.attempts} times (the app stopped while it ran); gave up"
                else:
                    row.status, row.run_at = "queued", now
                    row.reason = "interrupted (the app stopped while it ran); will run again"
                row.lease_until = None
                obs.record("job.recovered", details={"job_id": row.id, "kind": row.kind, "status": row.status})
                self._announce(session, row)
            if rows:
                after_commit(session, self.wake)
            return len(rows)

    # -- what the user can do --

    def cancel(self, job_id: int) -> dict:
        with Session(self.engine) as session, session.begin():
            row = self._get(session, job_id)
            if row.status == "queued":
                row.status, row.finished_at, row.reason = "cancelled", utc_now(), "cancelled by the user"
            elif row.status == "running":
                row.cancel_requested, row.reason = True, "cancel requested; stopping at the next safe point"
            else:
                raise JobStateError(f"job {job_id} is {row.status}; only waiting or running jobs can be cancelled")
            obs.record("job.cancel", details={"job_id": job_id, "status": row.status})
            self._announce(session, row)
            return job_dict(row)

    def retry(self, job_id: int) -> dict:
        with Session(self.engine) as session, session.begin():
            row = self._get(session, job_id)
            if row.status not in ("dead", "cancelled", "dropped"):
                raise JobStateError(f"job {job_id} is {row.status}; only dead, cancelled or dropped jobs can be retried")
            row.status, row.run_at, row.attempts, row.cancel_requested = "queued", utc_now(), 0, False
            row.max_attempts = self.get_settings().job_max_attempts
            row.finished_at, row.reason = None, "retried by the user"
            obs.record("job.retry_by_user", details={"job_id": job_id})
            self._announce(session, row)
            after_commit(session, self.wake)
            return job_dict(row)

    def cancel_requested(self, job_id: int) -> bool:
        with Session(self.engine) as session:
            return bool(session.scalar(select(JobRow.cancel_requested).where(JobRow.id == job_id)))

    # -- looking --

    @staticmethod
    def _get(session: Session, job_id: int) -> JobRow:
        row = session.get(JobRow, job_id)
        if row is None:
            raise NotFoundError(f"no job {job_id}")
        return row

    def get(self, job_id: int) -> dict:
        with Session(self.engine) as session:
            return job_dict(self._get(session, job_id))

    def list(self, status: str | None = None, kind: str | None = None, schedule_id: str | None = None,
             limit: int = 50, offset: int = 0) -> list[dict]:
        with Session(self.engine) as session:
            query = select(JobRow).order_by(JobRow.id.desc()).limit(limit).offset(offset)
            for column, value in ((JobRow.status, status), (JobRow.kind, kind), (JobRow.schedule_id, schedule_id)):
                if value is not None:
                    query = query.where(column == value)
            return [job_dict(row) for row in session.scalars(query)]

    def counts(self) -> dict[str, dict[str, int]]:
        """{"queued": {"reminder": 2}, "dead": {...}, ...}"""
        with Session(self.engine) as session:
            rows = session.execute(select(JobRow.status, JobRow.kind, func.count()).group_by(JobRow.status, JobRow.kind))
            result: dict[str, dict[str, int]] = {}
            for status, kind, n in rows:
                result.setdefault(status, {})[kind] = n
            return result

    def next_due(self) -> datetime | None:
        with Session(self.engine) as session:
            return session.scalar(select(func.min(JobRow.run_at)).where(JobRow.status == "queued"))
