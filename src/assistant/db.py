"""Opening the SQLite database safely, and upgrading its structure.

Connection rules (applied to every connection):
  foreign_keys=ON     SQLite ignores foreign keys unless asked; we need them.
  journal_mode=WAL    readers don't block the writer; a crash mid-write is rolled back.
  synchronous=FULL    a committed change survives even a power cut (battery dies).
  busy_timeout=5000   a second writer waits up to 5 s instead of failing at once.
  BEGIN IMMEDIATE     every transaction takes the write lock at its start, so two
                      writers queue up instead of both reading, then one failing.
"""
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, URL, create_engine, event

from assistant.observability import obs

log = logging.getLogger("assistant.db")

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
KEEP_BACKUPS = 5


def make_engine(db_file: Path) -> Engine:
    engine = create_engine(URL.create("sqlite", database=str(db_file)))

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):
        dbapi_conn.isolation_level = None  # let us send BEGIN ourselves (below)
        cursor = dbapi_conn.cursor()
        for pragma in ("foreign_keys=ON", "journal_mode=WAL", "synchronous=FULL", "busy_timeout=5000"):
            cursor.execute(f"PRAGMA {pragma}")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _on_begin(conn):
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


def _alembic_config() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    return cfg


def head_revision() -> str:
    return ScriptDirectory.from_config(_alembic_config()).get_current_head()


def current_revision(engine: Engine) -> str | None:
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def migrate(engine: Engine, revision: str = "head", downgrade: bool = False) -> None:
    """Move the database structure to `revision` (forwards, or back with downgrade=True)."""
    cfg = _alembic_config()
    with obs.step("db.migrate", target=revision, downgrade=downgrade):
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            if downgrade:
                command.downgrade(cfg, revision)
            else:
                command.upgrade(cfg, revision)


def backup_database(db_file: Path, backups_dir: Path, label: str) -> Path:
    """Copy the database with SQLite's backup API (safe even while it is open)."""
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = backups_dir / f"assistant-{stamp}-{label}.db"
    source, dest = sqlite3.connect(db_file), sqlite3.connect(target)
    try:
        source.backup(dest)
    finally:
        source.close()
        dest.close()
    for old in sorted(backups_dir.glob("assistant-*.db"))[:-KEEP_BACKUPS]:
        old.unlink()  # keep only the newest few
    return target


def init_db(settings) -> Engine:
    """Open the database and bring it up to date. Backs up first if an upgrade is needed."""
    is_new = not settings.db_file.exists()
    engine = make_engine(settings.db_file)
    current, head = current_revision(engine), head_revision()
    if current != head:
        if not is_new:
            backup = backup_database(settings.db_file, settings.backups_dir, f"before-{head}")
            log.info("Database upgrade %s -> %s; backup saved to %s", current, head, backup.name)
        migrate(engine, "head")
    return engine
