"""M5 through the local API: models, checked model changes, usage, the assistants,
conversations and streamed answers. Fake models; nothing leaves the machine."""
import json

import pytest
from fastapi.testclient import TestClient

from assistant.api.app import create_app
from assistant.config import init_settings
from assistant.llm.catalog import ModelInfo
from assistant.llm.errors import ProviderError
from assistant.llm.fake import tool_call
from tests.conftest import FAKE_KEY

TOKEN = "test-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def api(isolated, monkeypatch, fake):
    monkeypatch.setenv("DA_API_TOKEN", TOKEN)
    monkeypatch.setenv("DA_ANTHROPIC_API_KEY", FAKE_KEY)
    isolated.mkdir(parents=True, exist_ok=True)
    (isolated / "config.json").write_text(json.dumps({
        "default_model": "fake-large", "llm_fallback_models": ["fake-small"], "llm_retry_wait_seconds": 0}))
    app = create_app(init_settings(env_file=None), background=False, providers={"fake": fake})
    ctx = app.state.ctx
    ctx.gateway.sleep = lambda seconds: None
    ctx.gateway.catalog.add(ModelInfo("fake-large", "fake", "Fake large", 2.0, 10.0, tier=2))
    ctx.gateway.catalog.add(ModelInfo("fake-small", "fake", "Fake small", 0.1, 0.5, tier=1))
    ctx.gateway.catalog.add(ModelInfo("fake-huge", "fake", "Fake huge", 4.0, 20.0, tier=3))
    client = TestClient(app, base_url="http://127.0.0.1")
    client.seen = []                                          # every response body, to check for keys
    original = client.request

    def recording(*args, **kwargs):
        response = original(*args, **kwargs)
        client.seen.append(response.text)
        return response
    client.request = recording
    yield client, ctx
    assert all(FAKE_KEY not in body for body in client.seen), "an API response contained the key"
    ctx.stop_background()
    ctx.engine.dispose()


def events(sse_text: str) -> list[tuple[str, dict]]:
    out = []
    for block in sse_text.strip().split("\n\n"):
        name = block.split("\n")[0].removeprefix("event: ")
        out.append((name, json.loads(block.split("\n")[1].removeprefix("data: "))))
    return out


# ---- providers and models --------------------------------------------------------------

def test_providers_say_whether_they_are_configured_never_the_key(api):
    client, _ = api
    providers = {p["name"]: p for p in client.get("/api/v2/llm/providers", headers=AUTH).json()}
    assert providers["fake"]["configured"] is True
    assert set(providers["fake"]["models"]) == {"fake-large", "fake-small", "fake-huge"}
    settings = client.get("/api/v2/settings", headers=AUTH).json()
    assert "anthropic_api_key" not in settings


def test_models_list_prices_and_whether_they_can_be_used(api):
    client, _ = api
    models = {m["id"]: m for m in client.get("/api/v2/llm/models", headers=AUTH).json()}
    assert models["claude-sonnet-5-5"]["output_per_mtok"] == 10.0
    assert models["claude-sonnet-5-5"]["usable"] is False          # this app has only the fake provider
    assert models["fake-small"]["usable"] is True


def test_models_can_be_added_and_their_prices_changed(api):
    client, _ = api
    r = client.post("/api/v2/llm/models", headers=AUTH, json={
        "id": "fake-new", "provider": "fake", "input_per_mtok": 1, "output_per_mtok": 2, "tier": 1})
    assert r.status_code == 201 and r.json()["usable"] is True
    assert client.post("/api/v2/llm/models", headers=AUTH, json={
        "id": "fake-new", "provider": "fake", "input_per_mtok": 1, "output_per_mtok": 2}).status_code == 400
    r = client.patch("/api/v2/llm/models/fake-new", headers=AUTH, json={"output_per_mtok": 3})
    assert r.json()["output_per_mtok"] == 3


def test_disabling_a_model_in_use_warns(api):
    client, _ = api
    r = client.patch("/api/v2/llm/models/fake-large", headers=AUTH, json={"enabled": False})
    assert r.json()["warnings"] and r.json()["usable"] is False


# ---- changing the default model is checked ------------------------------------------------

def test_an_unusable_default_is_refused(api):
    client, _ = api
    r = client.put("/api/v2/llm/default", headers=AUTH, json={"model": "nope"})
    assert (r.status_code, r.json()["error"]["code"]) == (422, "model_unavailable")


def test_a_stronger_default_needs_confirmation(api):
    client, ctx = api
    r = client.put("/api/v2/llm/default", headers=AUTH, json={"model": "fake-huge"})
    assert (r.status_code, r.json()["error"]["code"]) == (409, "confirmation_needed")
    assert r.json()["error"]["details"]["warnings"]
    assert ctx.settings.default_model == "fake-large"
    r = client.put("/api/v2/llm/default", headers=AUTH, json={"model": "fake-huge", "confirm": True})
    assert r.status_code == 200 and r.json()["default_model"] == "fake-huge"


def test_models_cannot_be_changed_around_the_checks(api):
    client, _ = api
    for name in ("default_model", "assistant_models", "llm_fallback_models"):
        r = client.patch("/api/v2/settings", headers=AUTH, json={name: "fake-huge"})
        assert r.status_code == 400


def test_retry_and_fallback_settings_are_user_settings(api):
    client, ctx = api
    r = client.patch("/api/v2/settings", headers=AUTH, json={"llm_max_retries": 4, "llm_retry_on": ["timeout"]})
    assert r.status_code == 200 and ctx.settings.llm_max_retries == 4
    r = client.patch("/api/v2/settings", headers=AUTH, json={"llm_retry_on": ["sunspots"]})
    assert r.status_code == 422


def test_fallbacks_are_checked(api):
    client, ctx = api
    assert client.put("/api/v2/llm/fallbacks", headers=AUTH, json={"models": ["nope"]}).status_code == 422
    r = client.put("/api/v2/llm/fallbacks", headers=AUTH, json={"models": ["fake-small"]})
    assert r.status_code == 200 and ctx.settings.llm_fallback_models == ["fake-small"]


# ---- the assistants --------------------------------------------------------------------------

def test_the_assistants_say_which_model_they_use_and_why(api):
    client, _ = api
    assert client.put("/api/v2/assistants/tasks/model", headers=AUTH, json={"model": "fake-small"}).status_code == 200
    listed = {a["name"]: a for a in client.get("/api/v2/assistants", headers=AUTH).json()}
    assert set(listed) == {"general", "personal", "calendar", "tasks", "docs", "research", "tables"}
    assert listed["tasks"]["model"] == {"model": "fake-small", "reason": "set for the tasks assistant"}
    assert listed["general"]["model"]["reason"] == "the default model"
    assert client.put("/api/v2/assistants/tasks/model", headers=AUTH, json={"model": None}).json()[
        "effective"]["model"] == "fake-large"
    assert client.put("/api/v2/assistants/nobody/model", headers=AUTH, json={"model": None}).status_code == 404


def test_chat_then_read_the_conversation_back(api, fake):
    client, _ = api
    fake.script("fake-large", tool_call("create_task", title="Buy milk"), "Added 'Buy milk'.")
    r = client.post("/api/v2/assistants/tasks/chat", headers=AUTH, json={"message": "remind me to buy milk"})
    assert r.status_code == 200
    reply = r.json()
    assert reply["reply"] == "Added 'Buy milk'." and reply["actions"][0]["action"] == "task.created"
    conversations = client.get("/api/v2/conversations", headers=AUTH).json()["items"]
    assert conversations[0]["id"] == reply["conversation_id"] and conversations[0]["assistant"] == "tasks"
    messages = client.get(f"/api/v2/conversations/{reply['conversation_id']}/messages", headers=AUTH).json()
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[1]["meta"]["model"] == "fake-large"
    calls = client.get(f"/api/v2/llm/calls?conversation_id={reply['conversation_id']}", headers=AUTH).json()
    assert len(calls["items"]) == 2 and "input_text" not in calls["items"][0]
    full = client.get(f"/api/v2/llm/calls?conversation_id={reply['conversation_id']}&full=true", headers=AUTH)
    assert "remind me to buy milk" in full.json()["items"][-1]["input_text"]


def test_when_no_model_can_answer_the_error_lists_the_attempts(api, fake):
    client, _ = api
    fake.script("fake-large", *[ProviderError("overloaded")] * 3)
    fake.script("fake-small", ProviderError("credit_exhausted", f"key {FAKE_KEY} has no credit"))
    r = client.post("/api/v2/assistants/general/chat", headers=AUTH, json={"message": "hi"})
    assert (r.status_code, r.json()["error"]["code"]) == (503, "llm_unavailable")
    attempts = r.json()["error"]["details"]["attempts"]
    assert [(a["model"], a["error_kind"]) for a in attempts] == [("fake-large", "overloaded")] * 3 + [
        ("fake-small", "credit_exhausted")]


def test_usage_shows_the_total_cost(api, fake):
    client, _ = api
    client.post("/api/v2/assistants/general/chat", headers=AUTH, json={"message": "hi"})
    client.post("/api/v2/assistants/tasks/chat", headers=AUTH, json={"message": "hi"})
    usage = client.get("/api/v2/llm/usage", headers=AUTH).json()
    assert usage["totals"]["calls"] == 2 and usage["total_cost_usd"] > 0
    assert {g["key"] for g in usage["by_assistant"]} == {"general", "tasks"}
    later = client.get("/api/v2/llm/usage?since=2099-01-01T00:00:00Z", headers=AUTH).json()
    assert later["total_cost_usd"] == 0


def test_a_missing_key_gives_a_clear_error(isolated, monkeypatch):
    monkeypatch.setenv("DA_API_TOKEN", TOKEN)
    app = create_app(init_settings(env_file=None), background=False)          # real providers, no key
    client = TestClient(app, base_url="http://127.0.0.1")
    r = client.post("/api/v2/assistants/general/chat", headers=AUTH, json={"message": "hi"})
    assert (r.status_code, r.json()["error"]["code"]) == (503, "llm_not_configured")
    assert "DA_ANTHROPIC_API_KEY" in r.json()["error"]["message"]
    app.state.ctx.engine.dispose()


# ---- streaming ---------------------------------------------------------------------------------

def test_a_streamed_chat(api, fake):
    client, _ = api
    fake.script("fake-large", "You have nothing on tomorrow.")
    r = client.post("/api/v2/assistants/calendar/chat/stream", headers=AUTH, json={"message": "tomorrow?"})
    got = events(r.text)
    names = [n for n, _ in got]
    assert names[:2] == ["start", "conversation"] and names[-2:] == ["done", "end"]
    assert "".join(d["text"] for n, d in got if n == "chunk") == "You have nothing on tomorrow."
    assert got[-1][1]["reason"] == "complete" and got[-2][1]["model"] == "fake-large"


def test_a_streamed_chat_that_fails_ends_with_an_error_event(api, fake):
    client, _ = api
    fake.script("fake-large", *[ProviderError("timeout")] * 3)
    fake.script("fake-small", *[ProviderError("timeout")] * 3)
    r = client.post("/api/v2/assistants/general/chat/stream", headers=AUTH, json={"message": "hi"})
    got = events(r.text)
    error = [d for n, d in got if n == "error"][0]
    assert error["code"] == "llm_unavailable" and got[-1] == ("end", {"reason": "error", "chunks": 0})
