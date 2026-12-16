"""M7 through the local API and the command line (fake models; nothing leaves the machine)."""
import json

import pytest
from fastapi.testclient import TestClient

from assistant.api.app import create_app
from assistant.cli import main
from assistant.config import init_settings
from assistant.llm.catalog import ModelInfo
from tests.conftest import FAKE_KEY
from tests.run_fixtures import EMAIL, TRANSCRIPT, Brain

TOKEN = "test-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def api(isolated, monkeypatch, fake):
    monkeypatch.setenv("DA_API_TOKEN", TOKEN)
    monkeypatch.setenv("DA_ANTHROPIC_API_KEY", FAKE_KEY)
    isolated.mkdir(parents=True, exist_ok=True)
    (isolated / "config.json").write_text(json.dumps({
        "default_model": "fake-large", "llm_fallback_models": ["fake-small"], "llm_retry_wait_seconds": 0,
        "user_name": "Omar Haddad", "user_aliases": ["Omar"]}))
    app = create_app(init_settings(env_file=None), background=False, providers={"fake": fake})
    ctx = app.state.ctx
    ctx.gateway.sleep = lambda seconds: None
    ctx.gateway.catalog.add(ModelInfo("fake-large", "fake", "Fake large", 2.0, 10.0, tier=2))
    ctx.gateway.catalog.add(ModelInfo("fake-small", "fake", "Fake small", 0.1, 0.5, tier=1))
    fake.default = Brain()
    yield TestClient(app, base_url="http://127.0.0.1"), ctx
    ctx.stop_background()
    ctx.engine.dispose()


def work(ctx):
    ctx.worker.run_until_idle(kinds={"run.execute", "memory.maintain"})


def test_runs_need_the_token(api):
    client, _ = api
    assert client.get("/api/v2/runs").status_code == 401


def test_a_meeting_through_the_api_twice(api):
    client, ctx = api
    r = client.post("/api/v2/runs/meeting", json={"input": {"transcript": TRANSCRIPT, "title": "Weekly"}},
                    headers=AUTH)
    assert r.status_code == 202 and r.json()["run"]["status"] == "queued"
    run_id = r.json()["run"]["id"]
    work(ctx)
    run = client.get(f"/api/v2/runs/{run_id}", headers=AUTH).json()
    assert run["status"] == "done" and run["result"]["tasks_created"]
    again = client.post("/api/v2/runs/meeting", json={"input": {"transcript": TRANSCRIPT, "title": "Weekly"}},
                        headers=AUTH)
    assert again.status_code == 200 and again.json()["duplicate"]
    steps = client.get(f"/api/v2/runs/{run_id}/steps", headers=AUTH).json()
    assert ["parse"] in [s["ran"] for s in steps] and steps[-1]["next"] == []
    state = client.get(f"/api/v2/runs/{run_id}/steps/{steps[-1]['step_id']}", headers=AUTH).json()
    assert state["values"]["title"] == "Weekly"
    meetings = client.get("/api/v2/meetings", headers=AUTH).json()
    assert meetings[0]["title"] == "Weekly"
    detail = client.get(f"/api/v2/meetings/{meetings[0]['id']}", headers=AUTH).json()
    assert len(detail["commitments"]) == 4
    open_ = client.get("/api/v2/commitments", headers=AUTH).json()
    lena = next(c for c in open_ if c["owner"] == "Lena Fischer")
    closed = client.post(f"/api/v2/commitments/{lena['id']}/close", json={"note": "sent"}, headers=AUTH).json()
    assert closed["status"] == "done" and "sent" in closed["closed_by"]
    trends = client.get("/api/v2/meetings/trends", headers=AUTH).json()
    assert trends["people"]["Lena Fischer"]["kept_rate"] == 1.0


def test_bad_input_and_unknown_kinds_are_clear_errors(api):
    client, _ = api
    assert client.post("/api/v2/runs/meeting", json={"input": {}}, headers=AUTH).status_code == 400
    assert client.post("/api/v2/runs/poem", json={"input": {"x": 1}}, headers=AUTH).status_code == 404
    bad = client.post("/api/v2/runs/presentation", json={"input": {"topic": "x", "template": "nope"}}, headers=AUTH)
    assert bad.status_code == 400 and "no template" in bad.text
    assert client.post("/api/v2/runs/email", json={"input": {"message": "hi"}, "options": {"send": True}},
                       headers=AUTH).status_code == 400


def test_a_presentation_branch_and_comparison_through_the_api(api):
    client, ctx = api
    a = client.post("/api/v2/runs/presentation", json={"input": {"topic": "Launch", "slides": 6}},
                    headers=AUTH).json()["run"]["id"]
    work(ctx)
    page = client.get(f"/api/v2/runs/{a}/artifact", headers=AUTH)
    assert page.status_code == 200 and page.text.startswith("<!DOCTYPE html>")
    assert "default-src 'none'" in page.headers["content-security-policy"]
    step = next(s for s in client.get(f"/api/v2/runs/{a}/steps", headers=AUTH).json() if s["next"] == ["outline"])
    b = client.post(f"/api/v2/runs/{a}/branch", json={"step_id": step["step_id"], "changes": {"brand": "northwind"}},
                    headers=AUTH).json()["id"]
    work(ctx)
    report = client.get(f"/api/v2/runs/compare?a={a}&b={b}", headers=AUTH).json()
    assert {p["part"] for p in report["parts"] if not p["same"]} >= {"brand"}
    assert client.get("/api/v2/presentations/templates", headers=AUTH).json()[2]["builds_on"] == \
        ["base", "talk", "workshop"]
    assert "northwind" in client.get("/api/v2/presentations/brands", headers=AUTH).json()


def test_an_email_draft_through_the_api(api):
    client, ctx = api
    run_id = client.post("/api/v2/runs/email", json={"input": {"message": EMAIL}}, headers=AUTH).json()["run"]["id"]
    work(ctx)
    result = client.get(f"/api/v2/runs/{run_id}", headers=AUTH).json()["result"]
    assert result["sent"] is False and result["draft"]["body"]


def test_memory_through_the_api(api):
    client, ctx = api
    m = client.post("/api/v2/memory", json={"content": "Lives in Lisbon", "key": "home_city"}, headers=AUTH)
    assert m.status_code == 201
    memory_id = m.json()["memory"]["id"]
    why = client.get(f"/api/v2/memory/{memory_id}", headers=AUTH).json()
    assert "you said" in why["explanation"]
    fixed = client.patch(f"/api/v2/memory/{memory_id}", json={"content": "Lives in Porto"}, headers=AUTH).json()
    assert fixed["content"] == "Lives in Porto"
    assert client.post(f"/api/v2/memory/{memory_id}/confirm", headers=AUTH).json()["confidence"] == 0.95
    job = client.post("/api/v2/memory/maintain", headers=AUTH)
    assert job.status_code == 202
    work(ctx)
    gone = client.delete(f"/api/v2/memory/{memory_id}?never_keep=true", headers=AUTH).json()
    assert gone["blocked"] and client.get("/api/v2/memory", headers=AUTH).json() == []
    assert client.get(f"/api/v2/memory/{memory_id}", headers=AUTH).status_code == 404


# ---- the command line ----------------------------------------------------------------------------

def test_cli_memory_commands(isolated, capsys):
    assert main(["memory", "add", "Prefers", "short", "emails"]) == 0
    memory_id = capsys.readouterr().out.split("(")[-1].rstrip(")\n")
    assert main(["memory", "list"]) == 0 and "Prefers short emails" in capsys.readouterr().out
    assert main(["memory", "why", memory_id]) == 0 and "you said" in capsys.readouterr().out
    assert main(["memory", "forget", memory_id, "--never-keep"]) == 0
    assert "will not be learned again" in capsys.readouterr().out


def test_cli_run_without_a_key_fails_with_a_clear_reason(isolated, tmp_path, capsys):
    notes = tmp_path / "notes.txt"
    notes.write_text(TRANSCRIPT, encoding="utf-8")
    assert main(["run", "meeting", str(notes), "--title", "Weekly"]) == 1
    out = capsys.readouterr().out
    assert "failed" in out and "DA_ANTHROPIC_API_KEY" in out
    assert main(["runs", "list"]) == 0 and "meeting" in capsys.readouterr().out
    assert main(["commitments"]) == 0
