"""The local HTTP API, tested in-process (no network, no live server)."""
import json
import sys
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from assistant.api.app import create_app
from assistant.config import SettingsError, init_settings
from assistant.observability import Observer
from tests.conftest import make_file_tree

TOKEN = "test-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def setup(isolated, tmp_path, monkeypatch):
    """A running app with a workspace and a hook that writes what it was told to a file."""
    tree = make_file_tree(tmp_path / "files")
    told = tmp_path / "hook-told.jsonl"
    script = tmp_path / "hook.py"
    script.write_text("import sys\nopen(sys.argv[1], 'a', encoding='utf-8').write(sys.stdin.read() + '\\n')\n")
    monkeypatch.setenv("DA_API_TOKEN", TOKEN)
    monkeypatch.setenv("DA_WORKSPACES", json.dumps({"work": str(tree / "workspace")}))
    monkeypatch.setenv("DA_MAX_FILE_BYTES", "4096")
    monkeypatch.setenv("DA_HOOKS", json.dumps({
        "logger": {"events": ["task.completed", "task.created"], "command": [sys.executable, str(script), str(told)]},
        "broken": {"events": ["task.completed"], "command": [sys.executable, "-c", "import sys; sys.exit(3)"]},
    }))
    app = create_app(init_settings(env_file=None))
    client = TestClient(app, base_url="http://127.0.0.1")
    yield client, app.state.ctx, told, tree
    app.state.ctx.stop_background()
    app.state.ctx.engine.dispose()


@pytest.fixture
def client(setup):
    return setup[0]


def new_task(client, title="Send report", **headers):
    r = client.post("/api/v2/tasks", json={"title": title}, headers=AUTH | headers)
    assert r.status_code == 201, r.text
    return r.json()


# ---- starting up and who may call -------------------------------------------------

def test_refuses_to_start_without_a_real_token(isolated, monkeypatch):
    monkeypatch.setenv("DA_API_TOKEN", "change-me-to-a-long-random-string")
    with pytest.raises(SettingsError, match="DA_API_TOKEN"):
        create_app(init_settings(env_file=None))


def test_token_is_required_and_errors_have_one_shape(client):
    for headers in ({}, {"Authorization": "Bearer wrong-token-xxxxxxxxxxxx"}):
        r = client.get("/api/v2/tasks", headers=headers)
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "unauthorized" and r.json()["error"]["run_id"]
    assert client.get("/health").status_code == 200                       # health needs no token


def test_foreign_host_header_is_refused(client):
    assert client.get("/health", headers={"Host": "evil.example.com"}).status_code == 400


def test_docs_page_works_offline(client):
    html = client.get("/docs").text
    assert "/static/swagger/swagger-ui-bundle.js" in html and "cdn." not in html
    assert client.get("/static/swagger/swagger-ui-bundle.js").status_code == 200
    spec = client.get("/openapi.json").json()
    assert "/api/v2/tasks" in spec["paths"]
    # FastAPI writes OpenAPI 3.1; only Swagger UI 5+ can show it (4.x says "Unable to render this definition")
    assert spec["openapi"].startswith("3.1")
    assert "isOAS31" in client.get("/static/swagger/swagger-ui-bundle.js").text


# ---- tasks: stale copies and retries ----------------------------------------------

def test_create_read_update_delete_restore(client):
    task = new_task(client)
    r = client.get(f"/api/v2/tasks/{task['id']}", headers=AUTH)
    assert r.headers["ETag"] == '"1"'
    r = client.patch(f"/api/v2/tasks/{task['id']}", json={"status": "done"}, headers=AUTH | {"If-Match": '"1"'})
    assert r.json()["status"] == "done" and r.headers["ETag"] == '"2"'
    assert client.delete(f"/api/v2/tasks/{task['id']}", headers=AUTH | {"If-Match": '"2"'}).status_code == 200
    assert client.get(f"/api/v2/tasks/{task['id']}", headers=AUTH).status_code == 404
    assert client.post(f"/api/v2/tasks/{task['id']}/restore", headers=AUTH).json()["deleted_at"] is None
    actions = [h["action"] for h in client.get(f"/api/v2/tasks/{task['id']}/history", headers=AUTH).json()]
    assert actions == ["create", "update", "delete", "undelete"]


def test_change_without_if_match_is_refused(client):
    task = new_task(client)
    r = client.patch(f"/api/v2/tasks/{task['id']}", json={"title": "x"}, headers=AUTH)
    assert r.status_code == 428 and r.json()["error"]["code"] == "precondition_required"


def test_stale_browser_tab_cannot_overwrite(client):
    task = new_task(client)
    client.patch(f"/api/v2/tasks/{task['id']}", json={"title": "phone sync"}, headers=AUTH | {"If-Match": '"1"'})
    r = client.patch(f"/api/v2/tasks/{task['id']}", json={"title": "old tab"}, headers=AUTH | {"If-Match": '"1"'})
    assert r.status_code == 409
    assert r.json()["error"]["details"] == {"current_version": 2, "fields": ["title"]}
    merged = client.patch(f"/api/v2/tasks/{task['id']}", json={"notes": "from tab"}, headers=AUTH | {"If-Match": '"1"'})
    assert merged.status_code == 200 and merged.json()["title"] == "phone sync"   # different field: merged


def test_retried_create_happens_once(client):
    first = client.post("/api/v2/tasks", json={"title": "Import"}, headers=AUTH | {"Idempotency-Key": "row-17"})
    again = client.post("/api/v2/tasks", json={"title": "Import"}, headers=AUTH | {"Idempotency-Key": "row-17"})
    assert again.status_code == 201 and again.json()["id"] == first.json()["id"]
    assert again.headers["Idempotent-Replayed"] == "true"
    assert len(client.get("/api/v2/tasks", headers=AUTH).json()["items"]) == 1
    other = client.post("/api/v2/tasks", json={"title": "Different"}, headers=AUTH | {"Idempotency-Key": "row-17"})
    assert other.status_code == 422 and other.json()["error"]["code"] == "idempotency_key_reused"


def test_retried_update_is_not_a_conflict(client):
    task = new_task(client)
    headers = AUTH | {"If-Match": '"1"', "Idempotency-Key": "edit-1"}
    first = client.patch(f"/api/v2/tasks/{task['id']}", json={"title": "B"}, headers=headers)
    again = client.patch(f"/api/v2/tasks/{task['id']}", json={"title": "B"}, headers=headers)
    assert first.status_code == again.status_code == 200 and again.json()["version"] == 2


# ---- errors are consistent and safe -------------------------------------------------

def test_invalid_input_names_the_field_but_never_echoes_values(client):
    r = client.post("/api/v2/tasks", json={"title": "", "secret": "sk-ant-should-not-echo"}, headers=AUTH)
    assert r.status_code == 422
    fields = {d["field"] for d in r.json()["error"]["details"]}
    assert {"body.title", "body.secret"} <= fields
    assert "sk-ant-should-not-echo" not in r.text


def test_unknown_route_and_method_use_the_same_shape(client):
    assert client.get("/api/v2/nothing", headers=AUTH).json()["error"]["code"] == "not_found"
    assert client.put("/api/v2/tasks", json={}, headers=AUTH).json()["error"]["code"] == "method_not_allowed"


def test_unexpected_failure_hides_details(setup, monkeypatch):
    client, ctx, _, _ = setup
    from assistant import services

    def boom(*args, **kwargs):
        raise RuntimeError("internal detail sk-ant-leak-me")
    monkeypatch.setattr(services.TaskService, "list", boom)
    safe = TestClient(client.app, base_url="http://127.0.0.1", raise_server_exceptions=False)
    r = safe.get("/api/v2/tasks", headers=AUTH)
    assert r.status_code == 500 and r.json()["error"]["code"] == "internal_error"
    assert "sk-ant" not in r.text and "RuntimeError" not in r.text


# ---- limits ------------------------------------------------------------------------

def test_request_size_limit(client):
    r = client.post("/api/v2/notes", json={"title": "big", "body": "x" * 1_100_000}, headers=AUTH)
    assert r.status_code == 413 and r.json()["error"]["code"] == "request_too_large"


def test_rate_limit_can_be_tightened_live_and_says_when_to_retry(client):
    r = client.patch("/api/v2/settings", json={"rate_limit_per_minute": 3}, headers=AUTH)
    assert r.status_code == 200 and r.json()["rate_limit_per_minute"] == 3
    codes = [client.get("/api/v2/tasks", headers=AUTH).status_code for _ in range(6)]
    assert 429 in codes
    limited = client.get("/api/v2/tasks", headers=AUTH)
    assert limited.json()["error"]["code"] == "rate_limited" and int(limited.headers["Retry-After"]) >= 1


def test_boundary_and_hooks_cannot_be_changed_through_the_api(client):
    r = client.patch("/api/v2/settings", json={"workspaces": {"all": "C:/"}}, headers=AUTH)
    assert r.status_code == 400
    r = client.patch("/api/v2/settings", json={"retention_days": -1}, headers=AUTH)
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_setting"


# ---- versions ------------------------------------------------------------------------

def test_v1_still_works_but_announces_its_end(client):
    new_task(client)
    v1 = client.get("/api/v1/tasks", headers=AUTH)
    assert isinstance(v1.json(), list)
    assert v1.headers["Deprecation"] == "true" and "Sunset" in v1.headers and "successor" in v1.headers["Link"]
    v2 = client.get("/api/v2/tasks?limit=1", headers=AUTH)
    assert set(v2.json()) == {"items", "limit", "offset", "next_offset"} and v2.json()["next_offset"] == 1
    assert "Deprecation" not in v2.headers


# ---- observability -----------------------------------------------------------------

def test_every_request_is_recorded_with_its_run_id(setup):
    client, ctx, _, _ = setup
    r = client.get("/api/v2/tasks?q=private-words", headers=AUTH)
    run_file = next(ctx.settings.runs_dir.glob(f"*/*_{r.headers['X-Run-Id']}.jsonl"))
    entries = Observer.read_run(run_file)
    request_entry = next(e for e in entries if e["event"] == "http.request")
    assert request_entry["details"]["status_code"] == 200 and request_entry["duration_ms"] is not None
    assert "private-words" not in run_file.read_text(encoding="utf-8")       # query strings are not stored


# ---- hooks -------------------------------------------------------------------------

def test_local_scripts_hear_about_completed_tasks(setup):
    client, ctx, told, _ = setup
    task = new_task(client)
    client.patch(f"/api/v2/tasks/{task['id']}", json={"status": "done"}, headers=AUTH | {"If-Match": '"1"'})
    ctx.worker.run_until_idle()
    messages = [json.loads(line) for line in told.read_text(encoding="utf-8").splitlines()]
    assert [m["event"] for m in messages] == ["task.created", "task.completed"]
    assert messages[1]["record"]["status"] == "done"
    deliveries = client.get("/api/v2/hooks/deliveries", headers=AUTH).json()
    assert {(d["hook"], d["status"]) for d in deliveries} == {("logger", "ok"), ("broken", "failed")}


def test_no_hook_when_the_change_fails(setup):
    client, ctx, told, _ = setup
    task = new_task(client)
    ctx.worker.run_until_idle()
    before = told.read_text(encoding="utf-8")
    client.patch(f"/api/v2/tasks/{task['id']}", json={"status": "done"}, headers=AUTH | {"If-Match": '"9"'})
    ctx.worker.run_until_idle()
    assert told.read_text(encoding="utf-8") == before


# ---- calendar ------------------------------------------------------------------------

def test_weekly_meeting_moved_once_and_cancelled_once(client):
    created = client.post("/api/v2/events", headers=AUTH, json={
        "title": "Beacon sync", "start": "2026-03-06T16:00:00+05:30", "end": "2026-03-06T17:00:00+05:30",
        "rrule": "FREQ=WEEKLY;BYDAY=FR"}).json()
    assert created["timezone"] == "Asia/Kolkata"                         # default from settings
    window = {"start": "2026-03-01T00:00:00Z", "end": "2026-03-31T00:00:00Z"}
    occ = client.get("/api/v2/calendar", params=window, headers=AUTH).json()["items"]
    assert len(occ) == 4
    moved = client.post(f"/api/v2/events/{created['id']}/occurrences/move", headers=AUTH | {"If-Match": '"1"'}, json={
        "original_start": occ[1]["original_start"],
        "start": "2026-03-12T11:00:00+05:30", "end": "2026-03-12T12:00:00+05:30"})
    assert moved.status_code == 200, moved.text
    client.post(f"/api/v2/events/{created['id']}/occurrences/cancel", headers=AUTH | {"If-Match": '"2"'},
                json={"original_start": occ[2]["original_start"]})
    occ = client.get("/api/v2/calendar", params=window, headers=AUTH).json()["items"]
    assert [o["local_start"][:16] for o in occ] == ["2026-03-06T16:00", "2026-03-12T11:00", "2026-03-27T16:00"]
    assert [o["moved"] for o in occ] == [False, True, False]


def test_clash_hint_and_naive_times(client):
    client.post("/api/v2/events", headers=AUTH, json={
        "title": "Alpha steering", "start": "2026-03-04T15:00:00+05:30", "end": "2026-03-04T16:00:00+05:30"})
    second = client.post("/api/v2/events", headers=AUTH, json={
        "title": "Dentist", "start": "2026-03-04T15:30:00+05:30", "end": "2026-03-04T16:30:00+05:30"}).json()
    assert [c["title"] for c in second["clashes"]] == ["Alpha steering"]
    naive = client.post("/api/v2/events", headers=AUTH, json={
        "title": "x", "start": "2026-03-04T15:00:00", "end": "2026-03-04T16:00:00"})
    assert naive.status_code == 422


def test_moving_a_time_that_is_not_an_occurrence_fails(client):
    created = client.post("/api/v2/events", headers=AUTH, json={
        "title": "Weekly", "start": "2026-03-06T16:00:00+05:30", "end": "2026-03-06T17:00:00+05:30",
        "rrule": "FREQ=WEEKLY"}).json()
    r = client.post(f"/api/v2/events/{created['id']}/occurrences/cancel", headers=AUTH | {"If-Match": '"1"'},
                    json={"original_start": "2026-03-07T10:30:00Z"})
    assert r.status_code == 404


# ---- files ---------------------------------------------------------------------------

def test_files_inside_the_workspace(client):
    assert client.get("/api/v2/files", headers=AUTH).json() == ["work"]
    names = [e["name"] for e in client.get("/api/v2/files/work", params={"path": "scratch"}, headers=AUTH).json()]
    assert names == ["photo.bin"]                                          # hidden file not listed
    r = client.get("/api/v2/files/work/content", params={"path": "trip/केरल सूची.txt"}, headers=AUTH)
    assert r.json()["text"].startswith("नारियल") and r.headers["ETag"]


@pytest.mark.parametrize("path", ["../accountant/bank-statement-sample.txt", "../journal/2026-02-journal.md",
                                  "../workspace-old/old-contacts.csv", "C:/Windows/win.ini", "../does-not-exist.txt"])
def test_paths_outside_look_the_same_whether_or_not_they_exist(client, path):
    r = client.get("/api/v2/files/work/content", params={"path": path}, headers=AUTH)
    assert r.status_code == 404 and r.json()["error"] == {
        "code": "path_not_available", "message": "path not available", "run_id": r.json()["error"]["run_id"],
        "details": None}


def test_file_writes_need_the_current_etag(client, setup):
    tree = setup[3]
    url, path = "/api/v2/files/work/content", {"path": "drafts/new.md"}
    created = client.put(url, params=path, json={"text": "v1"}, headers=AUTH | {"If-None-Match": "*"})
    assert created.status_code == 200
    again = client.put(url, params=path, json={"text": "v1"}, headers=AUTH | {"If-None-Match": "*"})
    assert again.status_code == 412
    assert client.put(url, params=path, json={"text": "v2"}, headers=AUTH).status_code == 428
    assert client.put(url, params=path, json={"text": "v2"}, headers=AUTH | {"If-Match": '"stale"'}).status_code == 412
    ok = client.put(url, params=path, json={"text": "v2"}, headers=AUTH | {"If-Match": created.headers["ETag"]})
    assert ok.status_code == 200 and (tree / "workspace" / "drafts" / "new.md").read_text() == "v2"
    escape = client.put(url, params={"path": "../accountant/x.txt"}, json={"text": "x"}, headers=AUTH)
    assert escape.status_code == 404 and not (tree / "accountant" / "x.txt").exists()


def test_binary_and_large_files(client, setup):
    r = client.get("/api/v2/files/work/content", params={"path": "scratch/photo.bin"}, headers=AUTH)
    assert r.status_code == 415
    (setup[3] / "workspace" / "big.txt").write_text("x" * 5000)
    assert client.get("/api/v2/files/work/content", params={"path": "big.txt"}, headers=AUTH).status_code == 413


# ---- the same rules without HTTP ----------------------------------------------------

def test_services_work_without_the_api(setup):
    """Agents (M5) will call services directly; the rules must hold there too."""
    _, ctx, told, _ = setup
    with ctx.unit_of_work() as svc:
        task = svc.tasks.create("From an agent", actor="agent:tasks")
        svc.tasks.update(task.id, {"status": "done"}, expected_version=1, actor="agent:tasks")
    ctx.worker.run_until_idle()
    assert "task.completed" in told.read_text(encoding="utf-8")
    with ctx.unit_of_work() as svc:
        assert svc.tasks.history(task.id)[-1].actor == "agent:tasks"


def test_search_endpoint(client):
    client.post("/api/v2/notes", json={"title": "Café plan", "body": "Kochi"}, headers=AUTH)
    hits = client.get("/api/v2/search", params={"q": "cafe"}, headers=AUTH).json()
    assert [h["kind"] for h in hits] == ["notes"]
    assert client.get("/api/v2/search", params={"q": 'report ("'}, headers=AUTH).status_code == 200
