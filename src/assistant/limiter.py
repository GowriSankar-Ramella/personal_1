"""The work limiter: how much background work may run at the same time.

Two limits, both checked before a job is started:
  - in total: settings.max_background_jobs (live setting, default 2), and
  - per kind: e.g. hook deliveries one at a time (so a script hears about
    changes in order), imports one at a time (they write a lot).

Why this keeps the API responsive while a burst of jobs is due:
  - Requests never need a limiter slot: FastAPI runs them in its own
    thread pool, so at most `max_background_jobs` threads do background work,
    however many jobs are waiting.
  - Jobs keep their database transactions short (imports commit every few
    items), so a user's write waits milliseconds for the SQLite write lock,
    not minutes.
  - Waiting jobs simply stay in the queue (in the database), costing nothing.
"""
import threading
from typing import Callable


class WorkLimiter:
    def __init__(self, get_total: Callable[[], int], per_kind: dict[str, int] | None = None):
        self._get_total = get_total          # a function, so the limit can change while running
        self._per_kind = per_kind or {}
        self._running: dict[str, int] = {}
        self._lock = threading.Lock()

    def has_room(self) -> bool:
        with self._lock:
            return sum(self._running.values()) < self._get_total()

    def full_kinds(self) -> set[str]:
        """Kinds that are at their own limit right now (don't start another one)."""
        with self._lock:
            return {kind for kind, limit in self._per_kind.items() if self._running.get(kind, 0) >= limit}

    def started(self, kind: str) -> None:
        with self._lock:
            self._running[kind] = self._running.get(kind, 0) + 1

    def finished(self, kind: str) -> None:
        with self._lock:
            self._running[kind] = max(0, self._running.get(kind, 0) - 1)

    def snapshot(self) -> dict:
        with self._lock:
            running = {k: n for k, n in self._running.items() if n}
            return {"limit": self._get_total(), "running": running, "running_total": sum(running.values()),
                    "per_kind_limits": dict(self._per_kind)}
