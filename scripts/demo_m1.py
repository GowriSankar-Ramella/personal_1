"""M1 demonstration. Uses a throw-away data folder, so it never touches real data.

    python scripts/demo_m1.py
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(line_buffering=True)  # keep our prints in order with the commands' output


def assistant(*args: str) -> None:
    print(f"\n$ assistant {' '.join(args)}")
    # cwd=data_dir: the demo must not pick up your real .env
    subprocess.run([sys.executable, "-m", "assistant", *args], env=env, cwd=data_dir)


data_dir = Path(tempfile.mkdtemp(prefix="da-demo-"))
env = {k: v for k, v in os.environ.items() if not k.startswith("DA_")}
env["DA_DATA_DIR"] = str(data_dir)

print("1) Priya mistypes a setting value -> clear message, exit code 2")
assistant("--set", "log_level=verbose", "check")

print("\n2) A typo in a setting NAME in config.json -> suggestion")
(data_dir / "config.json").write_text('{"retension_days": 30}', encoding="utf-8")
assistant("check")
(data_dir / "config.json").unlink()

print("\n3) Change a setting from 'her own tool' (live) and one that needs a restart")
assistant("config-set", "log_level", "DEBUG")
assistant("config-set", "port", "9000")

print("\n4) Where things are kept")
assistant("where")

print("\n5) The run records written by the commands above:")
for path in sorted((data_dir / "runs").rglob("*.jsonl")):
    print("  ", path.relative_to(data_dir))
print(f"\nDemo data folder (safe to delete): {data_dir}")
