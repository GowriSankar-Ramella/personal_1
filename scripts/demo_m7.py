"""M7 demonstration: Omar's week, in a throw-away folder.

    python scripts/demo_m7.py

Uses FAKE models (tests/run_fixtures.Brain answers each step by simple rules: no key, no
network, no cost), so it is repeatable. With a real key the same runs call Claude.
"""
import json
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))                      # for tests/run_fixtures.py (made-up material)
root = Path(tempfile.mkdtemp(prefix="da-demo-m7-"))
os.environ.update({"DA_DATA_DIR": str(root / "data"), "DA_ANTHROPIC_API_KEY": "sk-ant-demo-not-a-real-key-123456"})
os.chdir(root)

from tests.run_fixtures import EMAIL, FOLLOW_UP, SCAM, TRANSCRIPT, Brain  # noqa: E402

(root / "data").mkdir()
(root / "data" / "config.json").write_text(json.dumps({
    "default_model": "demo-sonnet", "llm_fallback_models": ["demo-haiku"], "llm_retry_wait_seconds": 0.01,
    "user_name": "Omar Haddad", "user_aliases": ["Omar"]}))

from assistant import config                                         # noqa: E402
from assistant.db import init_db                                     # noqa: E402
from assistant.domain import TaskStatus, utc_now                     # noqa: E402
from assistant.llm.catalog import ModelInfo                          # noqa: E402
from assistant.llm.errors import ProviderError                       # noqa: E402
from assistant.llm.fake import FakeProvider                          # noqa: E402
from assistant.observability import obs                              # noqa: E402
from assistant.runs import meeting                                   # noqa: E402
from assistant.runs.engine import RunService                         # noqa: E402
from assistant.services import AppContext                            # noqa: E402

manager = config.init_settings(env_file=None)
config.ensure_data_dirs(manager.current)
obs.configure(manager.current.runs_dir)
fake = FakeProvider("demo")
brain = Brain()
fake.default = brain
ctx = AppContext(manager, init_db(manager.current), providers={"demo": fake})
ctx.gateway.catalog.add(ModelInfo("demo-sonnet", "demo", "Demo Sonnet", 2.0, 10.0, 2))
ctx.gateway.catalog.add(ModelInfo("demo-haiku", "demo", "Demo Haiku", 0.1, 0.5, 1))
ctx.gateway.sleep = lambda seconds: None
feed = []
publish = ctx.feed.publish
ctx.feed.publish = lambda topic, data: (feed.append((topic, data)), publish(topic, data))


def step(title: str) -> None:
    print(f"\n=== {title} " + "=" * max(0, 70 - len(title)))


def run(kind: str, data: dict, **kw) -> dict:
    out = ctx.runs.start(kind, data, **kw)
    if out["duplicate"]:
        print(out["message"])
        return out["run"]
    ctx.worker.run_until_idle(kinds={"run.execute"})
    return ctx.runs.get(out["run"]["id"])


def tasks() -> list:
    with ctx.unit_of_work() as svc:
        return svc.tasks.list(status=None, limit=None)


step("1. Tuesday: Omar pastes a meandering meeting")
print(TRANSCRIPT)
first = run("meeting", {"transcript": TRANSCRIPT, "title": "Weekly", "held_on": "2026-12-15"})
r = first["result"]
print(f"run {first['id']}: {first['status']}, ${first['cost_usd']:.4f}\nsummary: {r['summary']}")
for a in r["actions"]:
    src = a["sources"][0]
    print(f"  - {a['task']:<36} owner {a['owner']:<13} due {a['due'] or a['due_text'] or 'NO DATE':<9}"
          f" said by {src['speaker']} at {src['utterance']}" + "".join(f"\n      {c}" for c in a["changes"]))
print("tasks for Omar:", [t.title for t in tasks()])

step("2. An hour later he runs it again (and once more with force)")
run("meeting", {"transcript": TRANSCRIPT, "title": "Weekly", "held_on": "2026-12-15"})
forced = run("meeting", {"transcript": TRANSCRIPT, "title": "Weekly", "held_on": "2026-12-15"}, force=True)
print(f"forced re-analysis: new commitments {forced['result']['commitments_new']}, tasks created "
      f"{forced['result']['tasks_created']}; tasks now: {len(tasks())}")

step("3. A week later: promises are followed until closed")
later = run("meeting", {"transcript": FOLLOW_UP, "title": "Weekly 2", "held_on": "2026-12-22"})
print("closed because it was said to be done:", [c["text"] for c in later["result"]["closed_earlier"]])
mine = next(t for t in tasks() if t.title == "sort the launch checklist")
with ctx.unit_of_work() as svc:
    svc.tasks.update(mine.id, {"status": TaskStatus.DONE}, mine.version)
print("Omar ticks off his task -> open commitments:",
      [(c["owner"], c["text"]) for c in meeting.list_commitments(ctx, "open")])
with ctx.unit_of_work() as svc:
    trends = meeting.meeting_trends(svc.store.session, now=utc_now() + timedelta(days=30))
print("recurring topics:", [(t["topic"], t["meetings"]) for t in trends["recurring_topics"]])
print("a month later, slipping:", [(s["text"], s["why"]) for s in trends["slipping"]])

step("4. Wednesday: the service restarts while building his presentation")
down = {"on": True}


def slide(user):
    if down["on"] and '"Point 3"' in user:
        raise ProviderError("overloaded", "529 busy")           # the model service is down for this slide
    return Brain().presentation_slide(user, "")
brain.on("presentation.slide", slide)
deck_in = {"topic": "Launch plan", "template": "talk", "brand": "northwind", "slides": 7,
           "text": "Sign-ups by month: Sep 120, Oct 180, Nov 260"}
out = ctx.runs.start("presentation", deck_in)
ctx.worker.run_until_idle(kinds={"run.execute"})
waiting = ctx.runs.get(out["run"]["id"])
print(f"status {waiting['status']}: {waiting['error'][:90]}")
written = brain.seen["presentation.slide"]
ctx.runs.close()                                    # the process "stops"
ctx.runs = RunService(ctx)                          # ... and starts again: steps are read from disk
down["on"] = False
ctx.worker.run_until_idle(now=utc_now() + timedelta(hours=1), kinds={"run.execute"})
deck = ctx.runs.get(out["run"]["id"])
print(f"after the restart: {deck['status']}; slides written again: {brain.seen['presentation.slide'] - written}"
      f" (outline made {brain.seen['presentation.outline']}x)")
print("file:", deck["result"]["artifact"])
print("steps:", " -> ".join(",".join(s["ran"]) for s in ctx.runs.steps(deck["id"])[1:]))

step("5. A branch with the workshop template, compared side by side")
before_outline = next(s for s in ctx.runs.steps(deck["id"]) if s["next"] == ["outline"])
branch = ctx.runs.branch(deck["id"], before_outline["step_id"], {"template": "workshop"})
ctx.worker.run_until_idle(kinds={"run.execute"})
report = ctx.runs.compare(deck["id"], branch["id"])
for part in report["parts"]:
    if not part["same"] and part["part"] in ("template", "slides"):
        print(f"  {part['part']}: A {json.dumps(part['a'])[:70]}...\n  {' ' * len(part['part'])}  "
              f"B {json.dumps(part['b'])[:70]}...")
variant = ctx.runs.replay(deck["id"], options={"model": "demo-haiku", "variant": "cheaper model"})
ctx.worker.run_until_idle(kinds={"run.execute"})
v = ctx.runs.compare(deck["id"], variant["id"])
print(f"variant with another model: cost A ${v['a']['cost_usd']:.4f} vs B ${v['b']['cost_usd']:.4f}")

step("6. A reply to a colleague: the message contains a password")
mail = run("email", {"message": EMAIL, "instructions": "yes to meeting Tuesday"})
sent_to_model = "\n".join(str(m.content) for _, msgs in fake.calls for m in msgs)
print("flags:", [f["message"] for f in mail["result"]["flags"]])
print("the password reached the model:", "Tulip-4471" in sent_to_model)
print("draft:\n" + mail["result"]["draft"]["body"])
print("suggested tasks (not created):", [t["title"] for t in mail["result"]["suggested_tasks"]])
print(mail["result"]["note"])
scam = run("email", {"message": SCAM})
print("\na scam:", [f["kind"] for f in scam["result"]["flags"]])
print("reply:", scam["result"]["draft"]["body"])

step("7. Over weeks, memory: wrong, contradictory, out of date, unwanted")
mem = ctx.memory
reply = ctx.chat.send("general", "I live in Lisbon and I prefer short emails.")
ctx.worker.run_until_idle(now=utc_now() + timedelta(minutes=11), kinds={"memory.learn"})
mem.learn({"content": "Lives in Porto", "key": "home_city"},
          {"source": "conversation:later/message:x", "quote": "back home in Porto", "effect": "learned"},
          0.7, stated=False, actor="memory.learn")                                 # a contradiction
mem.remember("Is in Berlin this week", expires_at=utc_now() - timedelta(days=1))   # out of date
private = mem.remember("Has a hospital appointment on Friday", key="health")["memory"]
for m in mem.list():
    print(f"  {m['confidence']:.2f} {m['status']:<9} {m['content']}")
lisbon = next(m for m in mem.list() if m["content"] == "Lives in Lisbon")
print("\nWhy do you believe I live in Lisbon?\n" + mem.explain(lisbon["id"])["explanation"])
print("\nmaintenance:", {k: v for k, v in mem.maintain(check_documents=False).items() if v})
print(mem.forget(private["id"], never_keep=True)["message"])
print("learn it again?", mem.learn({"content": "Has a hospital appointment on Friday"},
                                   {"source": "x", "quote": "", "effect": "learned"}, 0.7, False, "memory.learn")["action"])
mem.confirm(lisbon["id"])
print("after Omar confirms Lisbon:", [(m["content"], m["status"]) for m in mem.list()])
print("overview:", json.dumps({k: v for k, v in mem.overview().items() if k in ("total", "by_status", "by_origin")}))

step("8. What a client following the live feed saw")
print(f"{sum(1 for t, _ in feed if t == 'runs')} 'runs' updates, e.g.:")
for _, data in [x for x in feed if x[0] == "runs"][:6]:
    print("  ", {k: data[k] for k in ("kind", "status", "message") if k in data})

ctx.stop_background()
print(f"\n(all data is in {root}; delete it when done)")
