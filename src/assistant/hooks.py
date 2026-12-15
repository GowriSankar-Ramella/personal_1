"""Event hooks: tell the user's own local scripts when things change.

Settings (config.json):
    "hooks": {"done-logger": {"events": ["task.completed"],
                              "command": ["python", "C:/scripts/on_done.py"]}}

How a script is told: it is started with the change as JSON on its standard
input, e.g. {"event": "task.completed", "at": "...", "record": {...}}.

Rules:
  - Durable (M4): each delivery is a "hook.deliver" job, saved in the SAME
    transaction as the change itself. So a change is never saved without its
    deliveries (or the other way round), even if the app dies a moment later.
  - Only after the change is saved: a failed save tells nobody.
  - In the background, so a slow script never slows the API down.
  - One delivery at a time, in the order the changes happened. A failed
    delivery (non-zero exit, timeout, missing program) is retried with growing
    waits; a retried one may arrive after later ones, so each message carries
    its time ("at") and the record's version.
  - No shell: the command list is run as-is.
  - Every attempt (ok / failed / timeout / error) is stored and can be listed
    (GET /api/v2/hooks/deliveries): "what has each script been told?".
"""
import json
import logging
import subprocess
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


class HookDeliveryFailed(Exception):
    """The script did not accept the message; the queue will retry."""


def enqueue_hook_jobs(queue, session: Session, changes: list[Change]) -> int:
    """One delivery job per (change, interested hook), in the caller's transaction."""
    hooks = queue.get_settings().hooks
    count = 0
    for change in changes:
        for name, hook in hooks.items():
            if change.event in hook.events or "*" in hook.events:
                payload = {"hook": name, "event": change.event, "at": utc_now().isoformat(), "record": change.record}
                queue.enqueue(session, "hook.deliver", payload)
                count += 1
    return count


def deliver_hook(job) -> dict:
    """Job handler for "hook.deliver"."""
    payload, settings = job.payload, job.app.settings
    name = payload["hook"]
    hook = settings.hooks.get(name)
    if hook is None:                                  # removed from config.json since: nothing to do
        return {"status": "skipped", "why": "hook no longer configured"}
    message = json.dumps({"event": payload["event"], "at": payload["at"], "record": payload["record"]},
                         ensure_ascii=False)
    status, exit_code, detail = "ok", None, ""
    try:
        result = subprocess.run(hook.command, input=message, capture_output=True, text=True,
                                encoding="utf-8", timeout=hook.timeout_seconds)
        exit_code = result.returncode
        if result.returncode != 0:
            status, detail = "failed", (result.stderr or "")[-500:]
    except subprocess.TimeoutExpired:
        status, detail = "timeout", f"no answer within {hook.timeout_seconds}s"
    except OSError as err:                            # e.g. the program does not exist
        status, detail = "error", str(err)
    obs.record("hook.delivery", status=status, details={"hook": name, "event": payload["event"],
                                                        "exit_code": exit_code, "attempt": job.attempt})
    with Session(job.app.engine) as session, session.begin():
        session.add(HookDeliveryRow(hook=name, event=payload["event"],
                                    record_id=str(payload["record"].get("id", "")), status=status,
                                    exit_code=exit_code, detail=redact(detail), at=utc_now()))
    if status != "ok":
        log.warning("Hook %s for %s: %s %s", name, payload["event"], status, redact(detail))
        raise HookDeliveryFailed(f"hook '{name}' {status}" + (f" (exit code {exit_code})" if exit_code else ""))
    return {"status": "ok"}
