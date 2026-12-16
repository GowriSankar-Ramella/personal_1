"""M6 demonstration: Hannah's research folder, in a throw-away folder.

    python scripts/demo_m6.py

Uses the no-download "hash" embedder and FAKE models (scripted answers, no key,
no network, no cost), so it is repeatable. With the MiniLM model downloaded
(`assistant knowledge setup-model`) and a real key, the same code runs for real.
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))                      # for tests/knowledge_fixtures.py (the made-up folder)
root = Path(tempfile.mkdtemp(prefix="da-demo-m6-"))
os.environ.update({"DA_DATA_DIR": str(root / "data"), "DA_ANTHROPIC_API_KEY": "sk-ant-demo-not-a-real-key-123456"})
os.chdir(root)

from tests.knowledge_fixtures import QUESTIONS, make_research_folder  # noqa: E402

research = make_research_folder(root / "home")
(root / "data").mkdir()
(root / "data" / "config.json").write_text(json.dumps({
    "default_model": "demo-sonnet", "llm_retry_wait_seconds": 0.01, "knowledge_embedder": "hash",
    "workspaces": {"research": str(research)},
    "assistant_workspaces": {"docs": ["research"], "research": ["research"], "tables": ["research"]}}))

from assistant import config                                         # noqa: E402
from assistant.db import init_db                                     # noqa: E402
from assistant.knowledge import tables                               # noqa: E402
from assistant.knowledge.retrieval import Retriever, record_eval, run_eval  # noqa: E402
from assistant.llm.catalog import ModelInfo                          # noqa: E402
from assistant.llm.fake import FakeProvider, tool_call               # noqa: E402
from assistant.observability import obs                              # noqa: E402
from assistant.services import AppContext                            # noqa: E402

manager = config.init_settings(env_file=None)
config.ensure_data_dirs(manager.current)
obs.configure(manager.current.runs_dir)
fake = FakeProvider("demo")
ctx = AppContext(manager, init_db(manager.current), providers={"demo": fake})
ctx.gateway.catalog.add(ModelInfo("demo-sonnet", "demo", "Demo Sonnet", 2.0, 10.0, 2))
kb = ctx.knowledge
retriever = Retriever(kb, ctx.queue)


def step(title: str) -> None:
    print(f"\n=== {title} " + "=" * max(0, 70 - len(title)))


def run_index(source_id: str) -> dict:
    with ctx.unit_of_work() as svc:
        job_id = ctx.queue.enqueue(svc.store.session, "knowledge.index", {"source_id": source_id}).id
    ctx.worker.run_until_idle(kinds={"knowledge.index"})
    job = ctx.queue.get(job_id)
    return job["result"] or {"status": job["status"], "error": job["last_error"]}


def show(question: str, assistant: str | None = "docs") -> None:
    result = retriever.search(question, assistant=assistant)
    print(f"Q: {question}\n   {'answerable' if result.answerable else 'NOT answerable'}: {result.reason}")
    for h in result.hits[:3]:
        print(f"   {h.score:.2f}  {h.path}  ({h.location}){'  STALE' if h.stale else ''}")
        print(f"         why: {'; '.join(h.why[:-1])}")
        for c in h.conflicts:
            print(f"         ! disagrees with {c['other_path']}: {c['other_says'][:90]}")


step("1. Hannah adds her research folder (the accountant's folder is one level above)")
source = kb.add_source("research", exclude=["misc/*"])          # the stray file is not hers
print(json.dumps(run_index(source["id"])))
status = kb.status()
print(f"documents {status['documents']}, passages {status['passages']}, vectors {status['vectors']}")
for d in status["not_indexed"]:
    print(f"not indexed: {d['path']} [{d['status']}] {d['detail']}")

step("2. Questions: answered, answered differently by two versions, not answered")
show("Who worked with Ana Costa on Project Atlas?")
show("How many sites were measured in the heat island study?")
show("What is the expiry date of my passport?")
show("How much was the tax refund for 2025?")          # in the accountant's folder: never reachable

step("3. Conflicts are shown, not silently resolved")
for c in kb.conflicts():
    print(f"#{c['id']} {c['kind']}: {c['a']['path']} says '{c['a']['claim']}'\n"
          f"      {c['b']['path']} says '{c['b']['claim']}'")

step("4. The docs assistant answers with sources (fake model)")
fake.script("demo-sonnet", tool_call("search_documents", question="Who worked with Ana Costa on Atlas?"),
            lambda messages: "Hannah Weber worked with Ana Costa on Project Atlas, March 2022 to June 2023 [S1].")
reply = ctx.chat.send("docs", "Who did Ana work with on Atlas, and when?")
print(reply["reply"])
print(f"grounded={reply['grounded']} invalid_citations={reply['invalid_citations']}")

step("5. The tables assistant: blank rows and a mislabelled column")
[table] = tables.list_tables(kb, "tables")
info = tables.describe(kb, table["id"], "tables")
print(f"{info['path']}: {info['rows']} rows, {info['blank_rows_dropped']} blank rows dropped")
print("warnings:", info["warnings"])
print(tables.query(kb, table["id"], "SELECT date AS person, SUM(hours) FROM t GROUP BY 1", "tables")["rows"])

step("6. She renames, edits and deletes files; the laptop dies half-way")
shutil.move(research / "drafts" / "draft-intro.txt", research / "drafts" / "intro FINAL v3.txt")
notes = research / "notes" / "meeting-2024-03.md"
notes.write_text(notes.read_text(encoding="utf-8") + "\nThe budget is 40,000 EUR.\n", encoding="utf-8")
(research / "data" / "hours.xlsx").unlink()
real_save = kb.save_document


def dies(*args, **kwargs):
    raise RuntimeError("battery died")


kb.save_document = dies
print("first run:", run_index(source["id"]), "(the rename was already recorded before it died)")
kb.save_document = real_save
job = ctx.queue.list(kind="knowledge.index")[0]
ctx.worker.run_until_idle(now=job["run_at"], kinds={"knowledge.index"})
print("resumed: ", ctx.queue.get(job["id"])["result"])
show("What is the budget?")

step("7. A damaged index is found and repaired")
kb.collection().delete(ids=kb.collection().get(limit=4)["ids"])
print("check: ", kb.check())
print("repair:", kb.repair()["done"])
print("check: ", kb.check())

step("8. Are answers better or worse than last month? (retrieval eval)")
history = root / "data" / "retrieval_evals.jsonl"
first = record_eval(history, run_eval(kb, QUESTIONS), QUESTIONS)
print("(hours.xlsx was deleted in step 6, so its question can no longer be answered)")
print(f"this month: score {first['score']} (hit@k {first['hit_at_k']}, mrr {first['mrr']}, "
      f"answerable {first['answerable_accuracy']})")
config.save_config_value(ctx.settings, "knowledge_min_relevance", 0.9)   # someone "tunes" a setting
ctx.settings_manager._stamp = None
ctx.settings_manager.reload_if_changed()
second = record_eval(history, run_eval(kb, QUESTIONS), QUESTIONS)
print(f"after a change: score {second['score']} -> {second['verdict']} ({second['change']:+})")

kb.close()
print(f"\n(all data is in {root}; delete it when done)")
