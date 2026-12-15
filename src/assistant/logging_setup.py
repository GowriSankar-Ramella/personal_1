"""Logging: readable on screen, machine-readable in a file, never shows secrets.

  console           ->  22:15:30 INFO  assistant.config [3f9a1c2b7d4e] Settings reloaded ...
  logs/assistant.log ->  {"ts": "...", "level": "INFO", "logger": "...", "run_id": "...", "msg": "..."}
"""
import json
import logging
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from assistant.observability import current_run_id
from assistant.redaction import redact

_OUR_HANDLER = "_assistant_handler"  # marks handlers we added, so setup can be re-run


class RedactAndTagFilter(logging.Filter):
    """Runs on every record before it is written: hides secrets, adds the run id."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()  # merges msg % args into one string
        if record.exc_info:  # include tracebacks so they get redacted too
            message += "\n" + logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
            record.exc_text = None
        record.msg = redact(message)
        record.args = None
        record.run_id = current_run_id() or "-"
        return True


class ConsoleHandler(logging.StreamHandler):
    """Writes to whatever sys.stderr is *now*, not what it was at startup.
    (Tools and test runners swap sys.stderr; a stale one may already be closed.)"""

    @property
    def stream(self):
        return sys.stderr

    @stream.setter
    def stream(self, value):
        pass  # ignore: we always look up sys.stderr


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps({
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "run_id": record.run_id,
            "msg": record.getMessage(),
        }, ensure_ascii=False)


def setup_logging(logs_dir: Path, level: str = "INFO") -> None:
    """Attach our console and file handlers to the 'assistant' logger."""
    logger = logging.getLogger("assistant")
    for handler in [h for h in logger.handlers if getattr(h, _OUR_HANDLER, False)]:
        logger.removeHandler(handler)
        handler.close()

    # If a handler ever fails, logging would print the failing record's raw
    # traceback to stderr, bypassing our redaction. Turn that off.
    logging.raiseExceptions = False

    console = ConsoleHandler()
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s [%(run_id)s] %(message)s",
                                           datefmt="%H:%M:%S"))

    logs_dir.mkdir(parents=True, exist_ok=True)
    file = RotatingFileHandler(logs_dir / "assistant.log", maxBytes=5_000_000, backupCount=3,
                               encoding="utf-8")
    file.setFormatter(JsonFormatter())

    for handler in (console, file):
        handler.addFilter(RedactAndTagFilter())
        setattr(handler, _OUR_HANDLER, True)
        logger.addHandler(handler)

    logger.setLevel(level)
    logger.propagate = False  # don't print everything twice via the root logger


def set_log_level(level: str) -> None:
    """Used by hot reload: change the level of a running app."""
    logging.getLogger("assistant").setLevel(level)
