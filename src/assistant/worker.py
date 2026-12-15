"""The worker: takes due jobs from the queue and runs them, within the limits.

One background thread (the "dispatcher") loops:
  1. every few seconds: let the scheduler fire due schedules, put back jobs
     whose worker vanished (recover), and renew the leases of running jobs;
  2. while the work limiter has room: claim the next due job (skipping paused
     kinds and kinds at their own limit) and hand it to a small thread pool.
It sleeps when there is nothing to do and is woken up as soon as a job is
added (JobQueue.wake), so new work starts immediately.

Every attempt is one observability run ("job.<kind>") recording: how long the
job waited, start, retry/dead/cancel/done, and duration.

Tests and the demo use run_until_idle(): the same steps, synchronously in the
calling thread, with a chosen "now".
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime

from assistant.domain import utc_now
from assistant.jobs import KINDS, JobCancelled, JobInfo
from assistant.observability import obs

log = logging.getLogger("assistant.worker")

MAX_THREADS = 4              # the upper bound of settings.max_background_jobs
HOUSEKEEPING_SECONDS = 5     # scheduler tick, recover, lease renewal


@dataclass
class JobContext:
    """What a job handler gets: the job, the app, and a way to report progress."""
    info: JobInfo
    app: object              # services.AppContext
    now: datetime            # when this attempt started

    @property
    def payload(self) -> dict:
        return self.info.payload

    @property
    def attempt(self) -> int:
        return self.info.attempts

    def progress(self, done: int, total: int | None = None, message: str = "") -> None:
        """Tell the feed how far along we are. Also the place where a cancel is noticed."""
        self.app.feed.publish("jobs", {"id": self.info.id, "kind": self.info.kind, "status": "running",
                                       "done": done, "total": total, "message": message})
        self.check_cancelled()

    def check_cancelled(self) -> None:
        if self.app.queue.cancel_requested(self.info.id):
            raise JobCancelled()


class Worker:
    def __init__(self, app):
        self.app = app
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pool: ThreadPoolExecutor | None = None
        self._running: set[int] = set()
        self._lock = threading.Lock()
        self._last_housekeeping = 0.0

    # -- background mode (assistant serve) --

    def start(self) -> None:
        if self._thread is not None:
            return
        self.app.queue.recover()                       # jobs that were running when the app last stopped
        self._pool = ThreadPoolExecutor(max_workers=MAX_THREADS, thread_name_prefix="job")
        self._thread = threading.Thread(target=self._loop, name="dispatcher", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10) -> None:
        if self._thread is None:
            return
        self._stop.set()
        self._wake.set()
        self._thread.join(timeout)
        self._pool.shutdown(wait=True, cancel_futures=False)   # let running jobs finish
        self._thread = self._pool = None
        self._stop.clear()

    def wake(self) -> None:
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                if time.monotonic() - self._last_housekeeping >= HOUSEKEEPING_SECONDS:
                    self.housekeeping()
                    self._last_housekeeping = time.monotonic()
                while self.app.limiter.has_room() and not self._stop.is_set():
                    job = self.app.queue.claim(exclude_kinds=self._blocked_kinds())
                    if job is None:
                        break
                    self._begin(job)
                    self._pool.submit(self._run_and_release, job)
            except Exception:                           # never let the dispatcher die
                log.exception("Dispatcher problem; continuing")
            self._wake.wait(timeout=1.0)
            self._wake.clear()

    def housekeeping(self, now: datetime | None = None) -> None:
        self.app.scheduler.tick(now)
        self.app.queue.recover(now)
        with self._lock:
            running = list(self._running)
        self.app.queue.renew_leases(running, now)

    def _blocked_kinds(self) -> set[str]:
        return set(self.app.settings.paused_job_kinds) | self.app.limiter.full_kinds()

    def _begin(self, job: JobInfo) -> None:
        self.app.limiter.started(job.kind)
        with self._lock:
            self._running.add(job.id)

    def _run_and_release(self, job: JobInfo) -> None:
        try:
            self.execute(job)
        finally:
            self.app.limiter.finished(job.kind)
            with self._lock:
                self._running.discard(job.id)
            self._wake.set()                            # a slot is free: look for more work

    # -- running one job --

    def execute(self, job: JobInfo, now: datetime | None = None) -> None:
        now = now or utc_now()
        kind = KINDS[job.kind]
        waited_ms = max(0.0, (now - job.run_at).total_seconds() * 1000)
        with obs.run(f"job.{job.kind}", job_id=job.id, attempt=job.attempts) as run:
            obs.record("job.start", details={"job_id": job.id, "kind": job.kind, "attempt": job.attempts,
                                             "waited_ms": round(waited_ms, 1)})
            started = time.perf_counter()
            try:
                result = kind.handler(JobContext(job, self.app, now))
            except JobCancelled:
                self.app.queue.mark_cancelled(job, run.run_id)
                obs.record("job.cancelled", details={"job_id": job.id})
            except Exception as err:
                status = self.app.queue.fail(job, err, run.run_id, now)
                obs.record("job.failed", status="error", duration_ms=_ms(started),
                           details={"job_id": job.id, "error_type": type(err).__name__, "next": status})
            else:
                self.app.queue.finish(job, result, run.run_id)
                obs.record("job.done", duration_ms=_ms(started), details={"job_id": job.id})

    # -- synchronous mode (tests, demo) --

    def run_until_idle(self, now: datetime | None = None, kinds: set[str] | None = None, limit: int = 1000) -> int:
        """Fire schedules, then run due jobs one by one until none are left. Returns how many ran."""
        self.housekeeping(now)
        ran = 0
        blocked = set(self.app.settings.paused_job_kinds)
        if kinds is not None:
            blocked |= set(KINDS) - kinds
        while ran < limit:
            job = self.app.queue.claim(now, exclude_kinds=blocked)
            if job is None:
                return ran
            self._begin(job)
            try:
                self.execute(job, now)
            finally:
                self.app.limiter.finished(job.kind)
                with self._lock:
                    self._running.discard(job.id)
            ran += 1
        return ran


def _ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 2)
