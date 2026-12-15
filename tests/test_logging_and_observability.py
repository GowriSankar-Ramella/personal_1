import json
import logging

import pytest

from assistant.config import load_settings
from assistant.logging_setup import set_log_level, setup_logging
from assistant.observability import Observer, obs

FAKE_KEY = "sk-ant-test-0123456789abcdef"


@pytest.fixture
def app(isolated, monkeypatch):
    """Settings with a (fake) key loaded, logging and observability switched on."""
    monkeypatch.setenv("DA_ANTHROPIC_API_KEY", FAKE_KEY)
    monkeypatch.setenv("DA_API_TOKEN", "local-token-abcdef")
    s = load_settings(env_file=None)
    setup_logging(s.logs_dir, "DEBUG")
    obs.configure(s.runs_dir)
    return s


def log_lines(s):
    return [json.loads(line) for line in (s.logs_dir / "assistant.log").read_text(encoding="utf-8").splitlines()]


# ---- logging --------------------------------------------------------------

def test_secrets_never_reach_log_file_or_console(capsys, app):
    log = logging.getLogger("assistant.test")
    log.info("calling provider with key %s", FAKE_KEY)
    log.info("header was Bearer local-token-abcdef")
    log.info("user pasted api_key=whatever123 into chat")
    try:
        raise RuntimeError(f"provider rejected {FAKE_KEY}")
    except RuntimeError:
        log.exception("call failed")

    file_text = (app.logs_dir / "assistant.log").read_text(encoding="utf-8")
    console_text = capsys.readouterr().err
    for text in (file_text, console_text):
        assert FAKE_KEY not in text
        assert "local-token-abcdef" not in text
        assert "whatever123" not in text
        assert "[REDACTED]" in text


def test_log_file_is_json_and_carries_run_id(app):
    log = logging.getLogger("assistant.test")
    with obs.run("test.logging") as run:
        log.info("inside a run: café 🛫")
    entry = log_lines(app)[-1]
    assert entry["run_id"] == run.run_id          # log lines link to the run file
    assert entry["msg"] == "inside a run: café 🛫"


def test_log_level_can_change_while_running(app):
    log = logging.getLogger("assistant.test")
    set_log_level("WARNING")
    log.info("hidden")
    log.warning("shown")
    messages = [e["msg"] for e in log_lines(app)]
    assert "shown" in messages and "hidden" not in messages


# ---- observability --------------------------------------------------------

def test_run_writes_one_file_with_timed_entries(app):
    with obs.run("test.simple") as run:
        with obs.step("work", items=3):
            pass
        obs.record("llm.call", cost_usd=0.0042, details={"model": "claude-sonnet-5-5"})

    path = obs.find_run(run.run_id)
    assert path == run.path
    assert path.parent.parent == app.runs_dir                 # runs/<date>/<file>
    assert run.run_id in path.name
    entries = Observer.read_run(path)
    assert [e["event"] for e in entries] == ["run.start", "work", "llm.call", "run.end"]
    assert all(e["run_id"] == run.run_id and e["ts"] for e in entries)
    assert entries[1]["duration_ms"] is not None and entries[1]["details"] == {"items": 3}
    assert entries[2]["cost_usd"] == 0.0042
    assert entries[3]["status"] == "ok"


def test_failure_is_recorded_and_still_raised(app):
    with pytest.raises(ValueError):
        with obs.run("test.failing") as run:
            with obs.step("parse"):
                raise ValueError("bad input")
    entries = Observer.read_run(run.path)
    step = next(e for e in entries if e["event"] == "parse")
    assert step["status"] == "error" and step["details"]["error_type"] == "ValueError"
    assert entries[-1]["event"] == "run.end" and entries[-1]["status"] == "error"


def test_sensitive_details_are_not_stored(app):
    with obs.run("test.secrets") as run:
        obs.record("call", details={"api_key": "abc", "prompt": f"use {FAKE_KEY}", "text": "x" * 1000})
    text = run.path.read_text(encoding="utf-8")
    assert FAKE_KEY not in text and '"abc"' not in text
    details = Observer.read_run(run.path)[1]["details"]
    assert details["api_key"] == "[REDACTED]"
    assert len(details["text"]) <= 201                        # long content is cut short


def test_each_run_gets_its_own_file(app):
    with obs.run("a") as first:
        pass
    with obs.run("b") as second:
        pass
    assert first.run_id != second.run_id and first.path != second.path


def test_observability_never_breaks_the_app(app, tmp_path):
    obs.configure(tmp_path / "missing-drive" / "runs")
    (tmp_path / "missing-drive").write_text("not a folder")   # writing will fail
    with obs.run("test.unwritable"):
        obs.record("still works")                             # no exception
