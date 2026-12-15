"""A small, repeatable check of the assistants: "did the new prompt make things better or worse?"

    assistant eval                 run every case in eval_cases.json against the configured models
    assistant eval --assistant tasks

Each case is a message plus simple checks on the answer (which change was made,
or none; words it must contain; a length limit). Cases run in a THROW-AWAY copy
of the database, so the user's real tasks and calendar are never touched.

Results are appended to <data_dir>/evals.jsonl with each assistant's prompt
version, so the pass rate and cost before and after a prompt edit can be
compared side by side. The calls are real model calls (they cost money) and
are copied into the real usage record as assistant "eval:<name>".
"""
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from assistant.agents.prompts import prompt_version
from assistant.config import SettingsManager
from assistant.db import init_db
from assistant.domain import Memory
from assistant.llm.errors import LLMExhaustedError, LLMRequestError
from assistant.models import LlmCallRow, LlmModelRow

CASES_FILE = Path(__file__).with_name("eval_cases.json")


def load_cases(path: Path = CASES_FILE, assistant: str | None = None) -> list[dict]:
    cases = json.loads(path.read_text(encoding="utf-8"))
    return [c for c in cases if assistant in (None, c["assistant"])]


def check(case: dict, reply: dict) -> list[str]:
    """The problems with one reply ([] = passed)."""
    checks, text, actions = case["checks"], reply["reply"], [a["action"] for a in reply["actions"]]
    problems = []
    if "action" in checks and checks["action"] not in actions:
        problems.append(f"expected a {checks['action']} change, got {actions or 'none'}")
    if checks.get("no_actions") and actions:
        problems.append(f"expected no change, but it did {actions}")
    if "contains_any" in checks and not any(w.lower() in text.lower() for w in checks["contains_any"]):
        problems.append(f"answer contains none of {checks['contains_any']}")
    if "max_words" in checks and len(text.split()) > checks["max_words"]:
        problems.append(f"answer has {len(text.split())} words, limit {checks['max_words']}")
    return problems


def _scratch_context(settings_manager, engine, folder: Path, providers):
    """An app on an empty database in `folder`, with the user's settings (models, styles,
    time zone) and the user's model catalog (prices may have been changed or models added)."""
    from assistant.services import AppContext
    current = settings_manager.current
    if current.config_file.exists():
        (folder / "config.json").write_text(current.config_file.read_text(encoding="utf-8"), encoding="utf-8")
    manager = SettingsManager(settings_manager.env_file, settings_manager.overrides | {"data_dir": str(folder)})
    scratch = init_db(manager.current)
    with Session(engine) as real, Session(scratch) as copy, copy.begin():
        for row in real.scalars(select(LlmModelRow)):
            copy.merge(LlmModelRow(**{c.key: getattr(row, c.key) for c in LlmModelRow.__table__.columns}))
    return AppContext(manager, scratch, providers)


def run_evals(settings_manager, engine, providers=None, assistant: str | None = None,
              cases: list[dict] | None = None) -> dict:
    cases = cases if cases is not None else load_cases(assistant=assistant)
    results = []
    with tempfile.TemporaryDirectory(prefix="assistant-eval-") as tmp:
        for n, case in enumerate(cases):
            folder = Path(tmp) / f"case{n}"
            folder.mkdir()
            ctx = _scratch_context(settings_manager, engine, folder, providers)
            try:
                with ctx.unit_of_work() as svc:
                    for title in case.get("setup", {}).get("tasks", []):
                        svc.tasks.create(title)
                    for fact in case.get("setup", {}).get("memories", []):
                        svc.store.memories.add(Memory(content=fact, source="eval"))
                try:
                    reply = ctx.chat.send(case["assistant"], case["message"])
                    problems = check(case, reply)
                except (LLMExhaustedError, LLMRequestError) as err:
                    reply, problems = {"reply": "", "actions": [], "cost_usd": 0.0, "model": None}, [str(err)]
                with Session(ctx.engine) as session:
                    calls = list(session.scalars(select(LlmCallRow)))
                    for row in calls:
                        session.expunge(row)
            finally:
                ctx.engine.dispose()
            with Session(engine) as session, session.begin():       # eval calls count in the real usage
                for row in calls:
                    data = {c.key: getattr(row, c.key) for c in LlmCallRow.__table__.columns if c.key != "id"}
                    session.add(LlmCallRow(**data | {"assistant": f"eval:{row.assistant}", "conversation_id": None}))
            results.append({"name": case["name"], "assistant": case["assistant"], "passed": not problems,
                            "problems": problems, "model": reply.get("model"),
                            "cost_usd": sum(r.cost_usd for r in calls), "reply": reply["reply"][:300]})
    report = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "prompt_versions": {c["assistant"]: prompt_version(c["assistant"]) for c in cases},
              "passed": sum(r["passed"] for r in results), "total": len(results),
              "cost_usd": round(sum(r["cost_usd"] for r in results), 6), "results": results}
    log_file = settings_manager.current.data_dir / "evals.jsonl"
    with log_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(report, ensure_ascii=False) + "\n")
    return report
