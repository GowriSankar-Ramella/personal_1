"""The observability system: one global recorder of what the app is doing.

Layout on disk (all times UTC):
    <data_dir>/runs/2026-03-05/20260305T221530Z_cli.check_3f9a1c2b7d4e.jsonl

One file per run. A "run" is one unit of work: a CLI command, and later
one API request, one background job or one agent run. Each line in the
file is one JSON entry:
    {"ts": ..., "run_id": ..., "run_name": ..., "event": ..., "status": ...,
     "duration_ms": ..., "cost_usd": ..., "details": {...}}

Usage:
    with obs.run("cli.check"):
        with obs.step("load_settings"):
            ...
        obs.record("llm.call", cost_usd=0.0021, details={"model": "..."})
"""
import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

from assistant.redaction import redact, redact_dict

log = logging.getLogger("assistant.observability")


class Run:
    """One unit of work, with its own id and its own file."""

    def __init__(self, name: str, runs_dir: Path):
        self.name = name
        self.run_id = uuid.uuid4().hex[:12]
        self.started = datetime.now(timezone.utc)
        stamp = self.started.strftime("%Y%m%dT%H%M%SZ")
        safe_name = "".join(c if c.isalnum() or c in "._-" else "_" for c in name)[:40]
        self.path = runs_dir / self.started.strftime("%Y-%m-%d") / f"{stamp}_{safe_name}_{self.run_id}.jsonl"


# Which run is active right now. A ContextVar keeps this correct even when
# many requests run at the same time (M3/M4): each sees its own run.
_current_run: ContextVar[Run | None] = ContextVar("current_run", default=None)


def current_run_id() -> str | None:
    run = _current_run.get()
    return run.run_id if run else None


class Observer:
    def __init__(self):
        self.runs_dir: Path | None = None
        self._lock = threading.Lock()
        self._warned = False

    def configure(self, runs_dir: Path) -> None:
        """Tell the observer where to write. Called once at startup."""
        self.runs_dir = Path(runs_dir)

    @contextmanager
    def run(self, name: str, **details):
        """Start a run; everything recorded inside belongs to it."""
        if self.runs_dir is None:
            raise RuntimeError("Observer not configured: call obs.configure(settings.runs_dir) first")
        run = Run(name, self.runs_dir)
        token = _current_run.set(run)
        start = time.perf_counter()
        self.record("run.start", details=details)
        status = "ok"
        try:
            yield run
        except BaseException as err:
            status = "error"
            self.record("run.error", status="error", details={"error_type": type(err).__name__})
            raise
        finally:
            self.record("run.end", status=status, duration_ms=_ms_since(start))
            _current_run.reset(token)

    @contextmanager
    def step(self, event: str, **details):
        """Time a piece of work inside the current run and record its outcome."""
        start = time.perf_counter()
        try:
            yield
        except Exception as err:
            self.record(event, status="error", duration_ms=_ms_since(start),
                        details={**details, "error_type": type(err).__name__, "error": str(err)})
            raise
        self.record(event, status="ok", duration_ms=_ms_since(start), details=details)

    def detached_run(self, name: str) -> Run | None:
        """A run used WITHOUT `with obs.run(...)`, for work that outlives one call stack,
        e.g. a streamed answer the client may cut off at any moment. Use record_to(run, ...)."""
        return Run(name, self.runs_dir) if self.runs_dir is not None else None

    def record(self, event: str, status: str = "ok", duration_ms: float | None = None,
               cost_usd: float | None = None, details: dict | None = None) -> None:
        """Write one entry to the current run. Never raises: observability must not break the app."""
        self.record_to(_current_run.get(), event, status, duration_ms, cost_usd, details)

    def record_to(self, run: Run | None, event: str, status: str = "ok", duration_ms: float | None = None,
                  cost_usd: float | None = None, details: dict | None = None) -> None:
        if run is None or self.runs_dir is None:
            return  # nothing to attach to; callers should be inside obs.run(...)
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "run_id": run.run_id,
            "run_name": run.name,
            "event": event,
            "status": status,
            "duration_ms": duration_ms,
            "cost_usd": cost_usd,
            "details": redact_dict(details or {}),
        }
        line = redact(json.dumps(entry, ensure_ascii=False))
        try:
            with self._lock:
                run.path.parent.mkdir(parents=True, exist_ok=True)
                with run.path.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except OSError as err:
            if not self._warned:  # warn once, not on every entry
                log.warning("Could not write observability record to %s: %s", run.path, err)
                self._warned = True

    def find_run(self, run_id: str) -> Path | None:
        """Find the file of a run by its id."""
        matches = list(self.runs_dir.glob(f"*/*_{run_id}.jsonl")) if self.runs_dir else []
        return matches[0] if matches else None

    @staticmethod
    def read_run(path: Path) -> list[dict]:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _ms_since(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 2)


# The one global observer the whole project uses.
obs = Observer()
