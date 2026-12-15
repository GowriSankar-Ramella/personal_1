"""Event hooks: tell the user's own local scripts when tasks or events change.

Settings (config.json):
    "hooks": {"done-logger": {"events": ["task.completed"],
                              "command": ["python", "C:/scripts/on_done.py"]}}

How a script is told: it is started with the change as JSON on its standard
input, e.g. {"event": "task.completed", "at": "...", "record": {...}}.

Rules:
  - Only AFTER the change is saved (a failed save tells nobody).
  - In the background, so a slow script never slows the API down.
  - One at a time, in the order the changes happened (a script never hears
    "completed" before "created", and two copies of it never run at once).
    Each run has a timeout, so one stuck script cannot block the rest for long.
  - No shell: the command list is run as-is.
  - Every delivery (ok / failed / timeout) is stored and can be listed (stretch:
    "see what each local script has been told").
  - M3 tries once. M4 moves this onto the durable job queue with retries.
"""
import json
import logging
import subprocess
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass

from sqlalchemy.orm import Session

from assistant.domain import utc_now
from assistant.models import HookDeliveryRow
from assistant.observability import obs
from assistant.redaction import redact

log = logging.getLogger("assistant.hooks")


@dataclass(frozen=True)
class Change:
    """Something that happened, e.g. Change("task.completed", task_as_json)."""
    event: str
    record: dict


class HookRunner:
    def __init__(self, engine, get_settings):
        self.engine = engine
        self.get_settings = get_settings          # a function: hooks are reloadable settings
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hook")   # 1 = in order
        self._pending: list[Future] = []

    def dispatch(self, changes: list[Change]) -> None:
        hooks = self.get_settings().hooks
        for change in changes:
            for name, hook in hooks.items():
                if change.event in hook.events or "*" in hook.events:
                    self._pending.append(self._pool.submit(self._deliver, name, hook, change))
        self._pending = [f for f in self._pending if not f.done()]

    def wait_idle(self, timeout: float = 30) -> None:
        """Wait for deliveries in flight (used by tests and at shutdown)."""
        wait(list(self._pending), timeout=timeout)

    def shutdown(self) -> None:
        self._pool.shutdown(wait=True)

    def _deliver(self, name: str, hook, change: Change) -> None:
        payload = json.dumps({"event": change.event, "at": utc_now().isoformat(), "record": change.record},
                             ensure_ascii=False)
        status, exit_code, detail = "ok", None, ""
        with obs.run(f"hook.{name}", event=change.event):
            try:
                result = subprocess.run(hook.command, input=payload, capture_output=True, text=True,
                                        encoding="utf-8", timeout=hook.timeout_seconds)
                exit_code = result.returncode
                if result.returncode != 0:
                    status, detail = "failed", (result.stderr or "")[-500:]
            except subprocess.TimeoutExpired:
                status, detail = "timeout", f"no answer within {hook.timeout_seconds}s"
            except OSError as err:                  # e.g. the program does not exist
                status, detail = "error", str(err)
            obs.record("hook.delivery", status=status, details={"hook": name, "exit_code": exit_code})
        if status != "ok":
            log.warning("Hook %s for %s: %s %s", name, change.event, status, detail)
        with Session(self.engine) as session, session.begin():
            session.add(HookDeliveryRow(hook=name, event=change.event, record_id=str(change.record.get("id", "")),
                                        status=status, exit_code=exit_code, detail=redact(detail), at=utc_now()))
