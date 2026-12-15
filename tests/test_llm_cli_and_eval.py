"""M5 on the command line, and the prompt eval (with fake models)."""
import json

from assistant.agents.evals import check, load_cases, run_evals
from assistant.cli import main
from assistant.llm.errors import ProviderError
from assistant.llm.fake import tool_call
from tests.conftest import FAKE_KEY


def test_model_shows_the_catalog_and_why_a_model_cannot_be_used(isolated, capsys):
    assert main(["model"]) == 0
    out = capsys.readouterr().out
    assert "Default model:   claude-sonnet-5-5" in out and "claude-haiku-5-5" in out
    assert "no Anthropic API key" in out


def test_model_use_is_checked_and_asks_before_a_dearer_model(isolated, monkeypatch, capsys):
    monkeypatch.setenv("DA_ANTHROPIC_API_KEY", FAKE_KEY)
    assert main(["model", "use", "claude-opus-5-5"]) == 1
    assert "Run again with --yes" in capsys.readouterr().out
    assert main(["model", "use", "claude-opus-5-5", "--yes"]) == 0
    assert json.loads((isolated / "config.json").read_text())["default_model"] == "claude-opus-5-5"
    assert main(["model", "use", "no-such-model"]) == 2
    assert "not in the model catalog" in capsys.readouterr().err


def test_chat_without_a_key_says_how_to_fix_it(isolated, capsys):
    assert main(["chat", "general", "hello"]) == 2
    assert "DA_ANTHROPIC_API_KEY" in capsys.readouterr().err


def test_usage_prints_the_total(isolated, capsys):
    assert main(["usage"]) == 0
    assert "Total: $0.0000 for 0 model calls" in capsys.readouterr().out


# ---- the eval -----------------------------------------------------------------------------

def test_the_eval_cases_file_is_valid():
    cases = load_cases()
    assert len(cases) >= 5 and {c["assistant"] for c in cases} == {"general", "tasks", "calendar", "personal"}
    assert len(load_cases(assistant="tasks")) == 2


def test_checks_catch_wrong_actions_and_long_answers():
    case = {"checks": {"no_actions": True, "contains_any": ["?"], "max_words": 3}}
    assert check(case, {"reply": "Which one?", "actions": []}) == []
    problems = check(case, {"reply": "I marked all of them done", "actions": [{"action": "task.completed"}]})
    assert len(problems) == 3


def test_the_eval_runs_in_a_scratch_database_and_counts_its_cost(llm_ctx, fake):
    with llm_ctx.unit_of_work() as svc:
        svc.tasks.create("My real task")
    cases = [
        {"name": "asks which report", "assistant": "tasks",
         "setup": {"tasks": ["Draft the report", "Send the report"]},
         "message": "Mark the report as done.", "checks": {"no_actions": True, "contains_any": ["?"]}},
        {"name": "creates a task", "assistant": "tasks", "message": "add: call plumber",
         "checks": {"action": "task.created"}},
    ]
    fake.script("fake-large", tool_call("complete_task", task="report"), "Which report do you mean?",
                *[ProviderError("invalid_request", "nope")])
    report = run_evals(llm_ctx.settings_manager, llm_ctx.engine, providers={"fake": fake}, cases=cases)
    assert (report["passed"], report["total"]) == (1, 2), report["results"]
    assert "not retried" in report["results"][1]["problems"][0]
    with llm_ctx.unit_of_work() as svc:
        assert [t.title for t in svc.tasks.list()] == ["My real task"]          # real data untouched
    from assistant.llm.usage import usage_report
    assert {g["key"] for g in usage_report(llm_ctx.engine)["by_assistant"]} == {"eval:tasks"}
    history = (llm_ctx.settings.data_dir / "evals.jsonl").read_text().splitlines()
    assert json.loads(history[-1])["prompt_versions"]["tasks"]
