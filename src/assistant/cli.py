"""Command line: `python -m assistant <command>` (or just `assistant <command>`).

  check                 validate settings and show the effective values
  where                 print where data, logs and run records are kept
  config-set KEY VALUE  change a setting in config.json (applies live if reloadable)
  db status|upgrade     show / bring the database structure up to date
  db downgrade REV      go back to an older database structure (backup made first)
  search WORDS...       full-text search over notes, tasks, messages and more
  retention             show the data-keeping rules and what would be removed
  retention --apply     remove it
  seed-import           load the seed data folder (seed_dir) into the database
  serve                 start the local API on 127.0.0.1 (docs at /docs), with the
                        scheduler and background worker
  jobs [--status S]     list background jobs and why they wait, died or were dropped
  jobs retry|cancel ID  give a dead job another go / stop a job
  new-token             print a random API token to put in .env

Any command accepts --set KEY=VALUE to override a setting for this run only.
"""
import argparse
import logging
import secrets
import sys

from assistant import db, retention
from assistant.config import (RELOADABLE, SettingsError, ensure_data_dirs, init_settings,
                              require_api_key, save_config_value)
from assistant.logging_setup import set_log_level, setup_logging
from assistant.observability import obs
from assistant.repository import DataError
from assistant.seed_import import SeedImporter
from assistant.store import open_store

log = logging.getLogger("assistant.cli")


def _parse_overrides(pairs: list[str]) -> dict:
    overrides = {}
    for pair in pairs:
        if "=" not in pair:
            raise SettingsError(f"--set expects KEY=VALUE, got '{pair}'")
        key, value = pair.split("=", 1)
        overrides[key.strip()] = value.strip()
    return overrides


def startup(overrides: dict | None = None, env_file=".env"):
    """Everything an entry point needs before doing work. Returns the SettingsManager."""
    manager = init_settings(env_file=env_file, overrides=overrides)
    settings = manager.current
    ensure_data_dirs(settings)
    setup_logging(settings.logs_dir, settings.log_level)
    obs.configure(settings.runs_dir)
    manager.on_change(lambda new, changed: set_log_level(new.log_level) if "log_level" in changed else None)
    return manager


def cmd_check(manager) -> int:
    s = manager.current
    print("Settings are valid.\n")
    for name in type(s).model_fields:
        value = getattr(s, name)
        shown = ("set" if value else "NOT SET") if "key" in name or "token" in name else value
        when = "live" if name in RELOADABLE else "restart"
        print(f"  {name:<18} = {shown}   ({when})")
    print(f"\n  seed data found: {s.seed_dir.exists()}")
    try:
        require_api_key(s)
    except SettingsError as err:
        print(f"\nWARNING: {err}")
    return 0


def cmd_where(manager) -> int:
    s = manager.current
    print(f"data folder : {s.data_dir}")
    print(f"config file : {s.config_file}")
    print(f"logs        : {s.logs_dir / 'assistant.log'}")
    print(f"run records : {s.runs_dir}  (one folder per day, one .jsonl file per run)")
    return 0


def cmd_config_set(manager, key: str, value: str) -> int:
    save_config_value(manager.current, key, value)
    if key in RELOADABLE:
        print(f"Saved {key}={value}. Running instances pick it up without a restart.")
    else:
        print(f"Saved {key}={value}. This setting needs a restart to take effect.")
    return 0


def cmd_db(manager, action: str, revision: str | None) -> int:
    s = manager.current
    engine = db.make_engine(s.db_file)
    if action == "status":
        print(f"database : {s.db_file}")
        print(f"structure: {db.current_revision(engine) or '(empty)'}  (latest: {db.head_revision()})")
    elif action == "upgrade":
        db.init_db(s)
        print(f"Database is at {db.current_revision(engine)}.")
    else:
        if not revision:
            raise SettingsError("db downgrade needs a target revision, e.g. 0001_initial")
        backup = db.backup_database(s.db_file, s.backups_dir, f"before-downgrade-{revision}")
        db.migrate(engine, revision, downgrade=True)
        print(f"Database is at {db.current_revision(engine)}. Backup: {backup}")
    return 0


def cmd_search(manager, words: list[str], kind: str | None) -> int:
    with open_store(db.init_db(manager.current)) as store:
        hits = store.search(" ".join(words), kinds=[kind] if kind else None)
    if not hits:
        print("No matches.")
    for hit in hits:
        print(f"[{hit.kind}] {hit.title or '(untitled)'}  id={hit.id}\n    {hit.snippet}")
    return 0


def cmd_retention(manager, do_apply: bool, days_ahead: int) -> int:
    s = manager.current
    print("Data-keeping rules:")
    for rule in retention.explain_rules(s):
        print(f"  - {rule}")
    with open_store(db.init_db(s)) as store:
        report = retention.apply(store, s) if do_apply else retention.preview(store, s, days_ahead=days_ahead)
    when = "Removed" if do_apply else ("Would be removed now" if days_ahead == 0 else f"Will expire within {days_ahead} days")
    print(f"\n{when}:")
    if report.is_empty():
        print("  nothing")
    for item in report.records:
        print(f"  [{item.kind}] {item.label} ({item.reason})")
    if report.old_versions:
        print(f"  {report.old_versions} old version(s) from change history")
    for folder in report.run_folders:
        print(f"  activity records for {folder}")
    return 0


def cmd_seed_import(manager) -> int:
    s = manager.current
    with open_store(db.init_db(s)) as store:
        result = SeedImporter(store, s.seed_dir, s.timezone).run()
    print("Imported:", ", ".join(f"{n} {k}" for k, n in result.counts.items()) or "nothing new")
    for problem in result.skipped:
        print(f"  skipped {problem}")
    return 0


def cmd_jobs(manager, action: str | None, job_id: int | None, status: str | None) -> int:
    from assistant.services import AppContext
    ctx = AppContext(manager, db.init_db(manager.current))
    if action in ("retry", "cancel"):
        if job_id is None:
            raise SettingsError(f"jobs {action} needs a job id, e.g. `assistant jobs {action} 12`")
        job = ctx.queue.retry(job_id) if action == "retry" else ctx.queue.cancel(job_id)
        print(f"Job {job['id']} ({job['kind']}) is now {job['status']}.")
        return 0
    jobs = ctx.queue.list(status=status, limit=50)
    if not jobs:
        print("No jobs.")
    for job in jobs:
        when = (job["finished_at"] or job["run_at"]).strftime("%Y-%m-%d %H:%M")
        print(f"#{job['id']:<5} {job['kind']:<15} {job['status']:<9} {when} UTC  attempts {job['attempts']}"
              + (f"\n       {job['reason']}" if job["reason"] else ""))
    return 0


def cmd_serve(manager) -> int:
    import uvicorn

    from assistant.api.app import create_app
    s = manager.current
    try:
        require_api_key(s)
    except SettingsError as err:
        log.warning("%s AI features will not work until it is set.", err)
    app = create_app(manager)
    print(f"API on http://{s.host}:{s.port}  (docs: http://{s.host}:{s.port}/docs)  Ctrl+C to stop")
    uvicorn.run(app, host=s.host, port=s.port, log_level="warning")
    return 0


def main(argv: list[str] | None = None) -> int:
    # Windows consoles default to a legacy code page that cannot print e.g. Hindi.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="assistant", description="Local desktop assistant")
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                        help="override a setting for this run only (repeatable)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="validate settings and show effective values")
    sub.add_parser("where", help="show where data, logs and run records are")
    p_set = sub.add_parser("config-set", help="change a setting in config.json")
    p_set.add_argument("key")
    p_set.add_argument("value")
    p_db = sub.add_parser("db", help="database structure: status, upgrade, downgrade")
    p_db.add_argument("action", choices=["status", "upgrade", "downgrade"])
    p_db.add_argument("revision", nargs="?")
    p_search = sub.add_parser("search", help="full-text search")
    p_search.add_argument("words", nargs="+")
    p_search.add_argument("--kind", help="only this kind, e.g. notes, tasks, messages")
    p_ret = sub.add_parser("retention", help="data-keeping rules and what they would remove")
    p_ret.add_argument("--apply", action="store_true", help="really remove it")
    p_ret.add_argument("--days-ahead", type=int, default=0, help="show what expires within N days")
    sub.add_parser("seed-import", help="load the seed data folder into the database")
    sub.add_parser("serve", help="start the local API, scheduler and background worker")
    p_jobs = sub.add_parser("jobs", help="background jobs: list, retry, cancel")
    p_jobs.add_argument("action", nargs="?", choices=["list", "retry", "cancel"], default="list")
    p_jobs.add_argument("job_id", nargs="?", type=int)
    p_jobs.add_argument("--status", choices=["queued", "running", "done", "dead", "cancelled", "dropped"])
    sub.add_parser("new-token", help="print a random API token for .env")
    args = parser.parse_args(argv)

    if args.command == "new-token":
        print(f"DA_API_TOKEN={secrets.token_urlsafe(32)}")
        return 0

    try:
        manager = startup(_parse_overrides(args.set))
        if args.command == "serve":
            return cmd_serve(manager)            # each request gets its own run
        with obs.run(f"cli.{args.command}"):
            if args.command == "check":
                return cmd_check(manager)
            if args.command == "where":
                return cmd_where(manager)
            if args.command == "config-set":
                return cmd_config_set(manager, args.key, args.value)
            if args.command == "db":
                return cmd_db(manager, args.action, args.revision)
            if args.command == "search":
                return cmd_search(manager, args.words, args.kind)
            if args.command == "retention":
                return cmd_retention(manager, args.apply, args.days_ahead)
            if args.command == "jobs":
                return cmd_jobs(manager, args.action, args.job_id, args.status)
            return cmd_seed_import(manager)
    except (SettingsError, DataError, FileNotFoundError, ValueError) as err:
        print(err, file=sys.stderr)  # a clear message, no traceback
        return 2


if __name__ == "__main__":
    sys.exit(main())
