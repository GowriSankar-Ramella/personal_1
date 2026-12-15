"""M3 demonstration: Aisha's week with the local API, in a throw-away folder.

    python scripts/demo_m3.py

Uses FastAPI's in-process test client, so no port is opened and the demo is
repeatable. `assistant serve` runs the same app for real.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
root = Path(tempfile.mkdtemp(prefix="da-demo-m3-"))
work, accountant = root / "files" / "workspace", root / "files" / "accountant"
for folder in (work / "drafts", accountant):
    folder.mkdir(parents=True)
(work / "drafts" / "report.md").write_text("# Beacon report\n", encoding="utf-8")
(accountant / "tax.csv").write_text("secret,1\n", encoding="utf-8")
log_file = root / "hook-log.jsonl"
hook_script = root / "on_done.py"
hook_script.write_text("import sys\nopen(sys.argv[1],'a',encoding='utf-8').write(sys.stdin.read()+'\\n')\n")

TOKEN = "demo-token-0123456789abcdef"
os.environ.update({
    "DA_DATA_DIR": str(root / "data"), "DA_API_TOKEN": TOKEN,
    "DA_WORKSPACES": json.dumps({"work": str(work)}),
    "DA_HOOKS": json.dumps({"done": {"events": ["task.completed"],
                                     "command": [sys.executable, str(hook_script), str(log_file)]}}),
})
os.chdir(root)                                    # keep the project's real .env out of the demo

from fastapi.testclient import TestClient          # noqa: E402

from assistant.api.app import create_app           # noqa: E402
from assistant.config import init_settings         # noqa: E402

app = create_app(init_settings(env_file=None))
api = TestClient(app, base_url="http://127.0.0.1")
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def show(label, r):
    body = r.json()
    print(f"{label}: {r.status_code}", body.get("error", {}).get("code", "") if isinstance(body, dict) else "")


show("1) No token", api.get("/api/v2/tasks"))
first = api.post("/api/v2/tasks", json={"title": "Import calendar"}, headers=AUTH | {"Idempotency-Key": "row-1"})
again = api.post("/api/v2/tasks", json={"title": "Import calendar"}, headers=AUTH | {"Idempotency-Key": "row-1"})
print("2) Restarted import sends row 1 twice -> same task:", first.json()["id"] == again.json()["id"],
      "| replayed:", again.headers.get("Idempotent-Replayed"))
task_id = first.json()["id"]
show("3) Malformed request", api.post("/api/v2/tasks", json={"title": ""}, headers=AUTH))
show("4) Copied path outside the work folder",
     api.get("/api/v2/files/work/content", params={"path": "../accountant/tax.csv"}, headers=AUTH))
api.patch(f"/api/v2/tasks/{task_id}", json={"title": "Import calendar (phone)"}, headers=AUTH | {"If-Match": '"1"'})
show("5) Week-old browser tab edits the same field",
     api.patch(f"/api/v2/tasks/{task_id}", json={"title": "old tab"}, headers=AUTH | {"If-Match": '"1"'}))
api.patch(f"/api/v2/tasks/{task_id}", json={"status": "done"}, headers=AUTH | {"If-Match": '"2"'})
app.state.ctx.worker.run_until_idle()
print("6) Her script was told:", [json.loads(line)["event"] for line in log_file.read_text().splitlines()])

meeting = api.post("/api/v2/events", headers=AUTH, json={
    "title": "Weekly sync", "start": "2026-03-23T09:00:00+00:00", "end": "2026-03-23T10:00:00+00:00",
    "timezone": "Europe/London", "rrule": "FREQ=WEEKLY;BYDAY=MO"}).json()
api.post(f"/api/v2/events/{meeting['id']}/occurrences/move", headers=AUTH | {"If-Match": '"1"'}, json={
    "original_start": "2026-03-30T08:00:00Z", "start": "2026-03-31T14:00:00+01:00", "end": "2026-03-31T15:00:00+01:00"})
occ = api.get("/api/v2/calendar", headers=AUTH,
              params={"start": "2026-03-20T00:00:00Z", "end": "2026-04-10T00:00:00Z"}).json()["items"]
print("7) Weekly meeting, moved once, across the UK clock change (local times):",
      [o["local_start"][5:16] for o in occ])

v1 = api.get("/api/v1/tasks", headers=AUTH)
print("8) Old API v1 still answers; headers say:", v1.headers["Deprecation"], v1.headers["Sunset"])
api.patch("/api/v2/settings", json={"rate_limit_per_minute": 2}, headers=AUTH)
codes = [api.get("/api/v2/tasks", headers=AUTH).status_code for _ in range(4)]
print("9) Rate limit tightened live to 2/min ->", codes)
print("\nRun records:", sorted(p.parent.name for p in (root / "data" / "runs").rglob("*.jsonl"))[:1],
      f"({len(list((root / 'data' / 'runs').rglob('*.jsonl')))} runs)")
app.state.ctx.stop_background()
app.state.ctx.engine.dispose()
print(f"Demo folder (safe to delete): {root}")
