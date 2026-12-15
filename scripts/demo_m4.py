"""M4 demonstration: Lena's weekend, in a throw-away folder.

    python scripts/demo_m4.py

Uses the in-process test client and passes the time in explicitly, so the
weekend (and a clock change) takes a second and the demo is repeatable.
`assistant serve` runs the same code with real threads and real time.
"""
import json
import logging
import os
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
root = Path(tempfile.mkdtemp(prefix="da-demo-m4-"))
work = root / "files" / "work"
(work / "inbox").mkdir(parents=True)
TOKEN = "demo-token-0123456789abcdef"
os.environ.update({
    "DA_DATA_DIR": str(root / "data"), "DA_API_TOKEN": TOKEN,
    "DA_WORKSPACES": json.dumps({"work": str(work)}), "DA_MAX_REQUEST_BYTES": "4096",
    "DA_HOOKS": json.dumps({"sync": {"events": ["reminder.due"],
                                     "command": [sys.executable, "-c", "import sys; sys.exit(1)"]}}),
})
os.chdir(root)

from fastapi.testclient import TestClient          # noqa: E402

from assistant.api.app import create_app           # noqa: E402
from assistant.api.background import streams       # noqa: E402
from assistant.config import init_settings, save_config_value   # noqa: E402

app = create_app(init_settings(env_file=None), background=False)
ctx = app.state.ctx
api = TestClient(app, base_url="http://127.0.0.1")
AUTH = {"Authorization": f"Bearer {TOKEN}"}
UTC = timezone.utc
save_config_value(ctx.settings, "timezone", "Europe/London")
logging.getLogger("assistant.hooks").setLevel(logging.ERROR)     # step 7 fails on purpose; keep the output tidy

print("1) A long answer streams in; Lena closes it halfway")
out = {}
reader = threading.Thread(target=lambda: out.update(text=api.get("/api/v2/briefing/stream?pace_ms=80", headers=AUTH).text))
reader.start()
while not streams.open_ids():
    time.sleep(0.01)
time.sleep(0.3)
api.post(f"/api/v2/streams/{streams.open_ids()[0]}/stop", headers=AUTH)
reader.join()
print("   pieces received:", out["text"].count("event: chunk"), "|", out["text"].strip().splitlines()[-1])

print("2) A big file over flaky wifi: the upload resumes")
data = b"%PDF-1.7\n" + os.urandom(9000)
up = api.post("/api/v2/uploads", headers=AUTH, json={"workspace": "work", "folder": "inbox",
                                                     "filename": "slides.pdf", "size": len(data)}).json()


def piece(offset, size=3000):
    return api.put(f"/api/v2/uploads/{up['id']}", content=data[offset:offset + size],
                   headers=AUTH | {"Upload-Offset": str(offset)})


piece(0), piece(3000)                                             # the answer to the 2nd piece is lost
retry = piece(3000)
print("   resend of piece 2 ->", retry.status_code, retry.json()["error"]["code"], retry.json()["error"]["details"])
piece(6000), piece(9000)
ctx.worker.run_until_idle()
print("   ->", api.get(f"/api/v2/uploads/{up['id']}", headers=AUTH).json()["stored_path"])

print("3) A file that is not what it claims")
fake = b"MZ" + bytes(500)
bad = api.post("/api/v2/uploads", headers=AUTH, json={"workspace": "work", "folder": "inbox",
                                                      "filename": "invoice.pdf", "size": len(fake)}).json()
api.put(f"/api/v2/uploads/{bad['id']}", content=fake, headers=AUTH | {"Upload-Offset": "0"})
ctx.worker.run_until_idle()
result = api.get(f"/api/v2/uploads/{bad['id']}", headers=AUTH).json()
print("   ->", result["status"], "-", result["detail"])

print("4) Friday evening: a reminder for early Monday, a daily one, and a morning briefing")
friday = datetime(2030, 3, 29, 18, 0, tzinfo=UTC)                   # UK clocks go forward on Sunday 31 March
sched = ctx.scheduler
sched.create("reminder", "Call the bank", datetime(2030, 4, 1, 7, 30), "local", payload={"text": "Call the bank"}, now=friday)
sched.create("reminder", "Vitamins", datetime(2030, 3, 30, 8, 0), "local", "FREQ=DAILY", {"text": "Vitamins"}, now=friday)
briefing = sched.create("daily_briefing", "Morning briefing", datetime(2030, 3, 30, 7, 0), "local", "FREQ=DAILY", now=friday)
alerts = sched.create("event_alerts", "Event alerts", datetime(2030, 3, 29, 0, 0), "local", "FREQ=MINUTELY;INTERVAL=5",
                      {"every_minutes": 5, "lead_minutes": 15}, now=friday)
with ctx.unit_of_work() as svc:
    svc.calendar.create("Team stand-up", datetime(2030, 4, 1, 9, 30, tzinfo=UTC) - timedelta(hours=1),
                        datetime(2030, 4, 1, 9, 45, tzinfo=UTC) - timedelta(hours=1), "Europe/London")
print("   briefing next:", briefing["next_run_local"])

print("5) The laptop is shut; she flies to India and back; the clocks change")
save_config_value(ctx.settings, "timezone", "Asia/Kolkata")
save_config_value(ctx.settings, "timezone", "Europe/London")

print("6) Monday 09:00 (BST): the machine wakes up having missed things")
monday = datetime(2030, 4, 1, 8, 0, tzinfo=UTC)
ran = ctx.worker.run_until_idle(monday)
print(f"   {ran} jobs ran. What happened to each scheduled one, and why:")
jobs = [j for j in api.get("/api/v2/jobs?limit=50", headers=AUTH).json()["items"]
        if j["schedule_id"] and j["kind"] != "hook.deliver"]
for job in sorted(jobs, key=lambda j: j["id"]):
    why = job["reason"][:95] + ("..." if len(job["reason"]) > 95 else "")
    print(f"   #{job['id']:<3} {job['kind']:<15} {job['status']:<8} {why}")
latest = api.get("/api/v2/briefing/latest", headers=AUTH).json()
print("   briefing for", latest["date"], "also covers", latest["missed_days"])

print("7) One job keeps failing (her phone-sync hook script)")
for minutes in (1, 2, 5, 10):
    ctx.worker.run_until_idle(monday + timedelta(minutes=minutes))
dead = api.get("/api/v2/jobs?status=dead", headers=AUTH).json()["items"]
print(f"   {len(dead)} delivery jobs gave up; why:", dead[0]["reason"][:110] if dead else "-")
print("   retry by hand ->", api.post(f"/api/v2/jobs/{dead[0]['id']}/retry", headers=AUTH).json()["status"])

print("8) One screen shows what everything is doing (the feed)")
topics = {}
for update in ctx.feed.recent():
    topics[update["topic"]] = topics.get(update["topic"], 0) + 1
print("   updates by topic:", topics)
print("   queue:", api.get("/api/v2/queue", headers=AUTH).json()["counts"])
week = {"start": "2030-04-01T00:00:00Z", "end": "2030-04-08T00:00:00Z"}
api.get("/api/v2/calendar", params=week, headers=AUTH)
api.get("/api/v2/calendar", params=week, headers=AUTH)          # same question, nothing changed: from the cache
print("   cache:", api.get("/api/v2/cache", headers=AUTH).json())
print(f"\nEverything was written under {root}")
