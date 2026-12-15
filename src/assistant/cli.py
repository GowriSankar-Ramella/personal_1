"""Command line: `python -m assistant <command>` (or just `assistant <command>`).

  check                 validate settings and show the effective values
  where                 print where data, logs and run records are kept
  config-set KEY VALUE  change a setting in config.json (applies live if reloadable)

Any command accepts --set KEY=VALUE to override a setting for this run only.
"""
import argparse
import logging
import sys

from assistant.config import (RELOADABLE, SettingsError, ensure_data_dirs, init_settings,
                              require_api_key, save_config_value)
from assistant.logging_setup import set_log_level, setup_logging
from assistant.observability import obs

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="assistant", description="Local desktop assistant")
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                        help="override a setting for this run only (repeatable)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="validate settings and show effective values")
    sub.add_parser("where", help="show where data, logs and run records are")
    p_set = sub.add_parser("config-set", help="change a setting in config.json")
    p_set.add_argument("key")
    p_set.add_argument("value")
    args = parser.parse_args(argv)

    try:
        manager = startup(_parse_overrides(args.set))
        with obs.run(f"cli.{args.command}"):
            if args.command == "check":
                return cmd_check(manager)
            if args.command == "where":
                return cmd_where(manager)
            return cmd_config_set(manager, args.key, args.value)
    except SettingsError as err:
        print(err, file=sys.stderr)  # a clear message, no traceback
        return 2


if __name__ == "__main__":
    sys.exit(main())
