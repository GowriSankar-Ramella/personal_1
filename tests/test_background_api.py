"""M4 through the local API: uploads, imports, schedules, jobs, streaming, the feed,
and staying responsive while background work runs. In-process, no network."""
import asyncio
import hashlib
import io
import json
import sys
import threading
import time
import zipfile
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from assistant.api.app import create_app
from assistant.api.background import streams
from assistant.api.streaming import StreamRegistry, sse_events
from assistant.config import init_settings
from assistant.domain import utc_now
from assistant.jobs import JobKind, register
from assistant.worker import JobContext
from tests.conftest import make_file_tree

TOKEN = "test-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def setup(isolated, tmp_path, monkeypatch):
    tree = make_file_tree(tmp_path / "files")
    script = tmp_path / "hook.py"
    script.write_text("import sys\nsys.stdin.read()\n")
    monkeypatch.setenv("DA_API_TOKEN", TOKEN)
    monkeypatch.setenv("DA_WORKSPACES", json.dumps({"work": str(tree / "workspace")}))
    monkeypatch.setenv("DA_MAX_UPLOAD_BYTES", "100000")
    monkeypatch.setenv("DA_MAX_REQUEST_BYTES", "4096")
    monkeypatch.setenv("DA_JOB_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("DA_JOB_RETRY_BASE_SECONDS", "1")
    monkeypatch.setenv("DA_HOOKS", json.dumps({
        "logger": {"events": ["task.completed"], "command": [sys.executable, str(script)]},
        "broken": {"events": ["task.completed"], "command": [sys.executable, "-c", "import sys; sys.exit(3)"]},
    }))
    app = create_app(init_settings(env_file=None), background=False)
    yield TestClient(app, base_url="http://127.0.0.1"), app.state.ctx, tree / "workspace"
    app.state.ctx.stop_background()
    app.state.ctx.engine.dispose()


# ---- uploads -------------------------------------------------------------------------------

def start_upload(client, data: bytes, filename: str, folder="drafts", **extra):
    body = {"workspace": "work", "folder": folder, "filename": filename, "size": len(data)} | extra
    return client.post("/api/v2/uploads", json=body, headers=AUTH)


def put(client, upload_id, offset, piece):
    return client.put(f"/api/v2/uploads/{upload_id}", content=piece,
                      headers=AUTH | {"Upload-Offset": str(offset), "Content-Type": "application/octet-stream"})


def upload(client, ctx, data: bytes, filename: str, **extra) -> dict:
    up = start_upload(client, data, filename, **extra).json()
    for offset in range(0, len(data), 3000):
        assert put(client, up["id"], offset, data[offset:offset + 3000]).status_code == 200
    ctx.worker.run_until_idle()
    return client.get(f"/api/v2/uploads/{up['id']}", headers=AUTH).json()


def test_an_interrupted_upload_resumes_where_it_stopped(setup):
    client, ctx, work = setup
    data = b"%PDF-1.7\n" + bytes(range(256)) * 30          # ~7.7 KB, sent in pieces of 3000 bytes
    up = start_upload(client, data, "report.pdf", sha256=hashlib.sha256(data).hexdigest()).json()
    assert up["status"] == "receiving" and up["received"] == 0
    assert put(client, up["id"], 0, data[:3000]).json()["received"] == 3000
    put(client, up["id"], 3000, data[3000:6000])           # arrives, but the wifi drops before the answer
    retry = put(client, up["id"], 3000, data[3000:6000])   # so the client sends it again
    assert retry.status_code == 409 and retry.json()["error"]["code"] == "offset_mismatch"
    assert retry.json()["error"]["details"] == {"offset": 6000}
    assert client.get(f"/api/v2/uploads/{up['id']}", headers=AUTH).json()["received"] == 6000
    last = put(client, up["id"], 6000, data[6000:]).json()
    assert last["status"] == "checking" and last["job_id"]          # checked in the background
    assert not (work / "drafts" / "report.pdf").exists()
    ctx.worker.run_until_idle()
    done = client.get(f"/api/v2/uploads/{up['id']}", headers=AUTH).json()
    assert done["status"] == "stored" and done["stored_path"] == "drafts/report.pdf"
    assert (work / "drafts" / "report.pdf").read_bytes() == data
    assert any(u["data"]["status"] == "stored" for u in ctx.feed.recent({"uploads"}))
    # the same name again never overwrites
    assert upload(client, ctx, data, "report.pdf")["stored_path"] == "drafts/report (2).pdf"


def _office(extra: dict[str, str] | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        for name, content in (extra or {"word/document.xml": "<w:document/>"}).items():
            z.writestr(name, content)
    return buffer.getvalue()


@pytest.mark.parametrize("filename, data, why", [
    ("invoice.pdf", b"MZ\x90\x00" + b"\x00" * 200, "program"),
    ("holiday.png", b"just some text pretending\n", "content is something else"),
    ("notes.txt", b"\xff\xfe\x00h\x00i", "binary"),
    ("notes.md", "café".encode("latin-1"), "not UTF-8"),
    ("letter.docx", b"PK\x03\x04" + b"\x00" * 100, "damaged"),
    ("bomb.docx", _office({"word/document.xml": "0" * 5_000_000}), "zip bomb"),
])
def test_files_that_are_not_what_they_claim_are_rejected(setup, filename, data, why):
    client, ctx, work = setup
    result = upload(client, ctx, data, filename)
    assert result["status"] == "rejected" and why in result["detail"]
    assert not (work / "drafts" / filename).exists()
    assert not list(ctx.settings.uploads_dir.glob("*.part"))          # nothing left lying around


def test_real_documents_and_text_are_accepted(setup):
    client, ctx, work = setup
    assert upload(client, ctx, _office(), "letter.docx")["status"] == "stored"
    assert upload(client, ctx, "नमस्ते, café\n".encode(), "greeting.txt")["status"] == "stored"
    damaged = upload(client, ctx, b"%PDF-1.4 hello", "x.pdf", sha256="0" * 64)
    assert damaged["status"] == "rejected" and "checksum" in damaged["detail"]


@pytest.mark.parametrize("change, code", [
    ({"filename": "../evil.txt"}, 400), ({"filename": ".env"}, 400), ({"filename": "setup.exe"}, 400),
    ({"filename": "CON.txt"}, 400), ({"size": 200_000}, 400), ({"folder": "../accountant"}, 404),
    ({"workspace": "journal"}, 404),
])
def test_uploads_are_checked_before_any_data_is_sent(setup, change, code):
    client, _, _ = setup
    body = {"workspace": "work", "folder": "drafts", "filename": "a.txt", "size": 10} | change
    assert client.post("/api/v2/uploads", json=body, headers=AUTH).status_code == code


def test_an_upload_can_be_abandoned(setup):
    client, ctx, _ = setup
    up = start_upload(client, b"hello world", "a.txt").json()
    put(client, up["id"], 0, b"hello")
    assert client.delete(f"/api/v2/uploads/{up['id']}", headers=AUTH).json()["status"] == "aborted"
    assert put(client, up["id"], 5, b" world").json()["error"]["code"] == "invalid_state"
    assert not list(ctx.settings.uploads_dir.glob("*.part"))


# ---- long imports, cancelled ----------------------------------------------------------------

def test_a_long_import_runs_in_the_background_and_can_be_cancelled(setup, monkeypatch):
    client, ctx, work = setup
    export = work / "old-export" / "notes"
    export.mkdir(parents=True)
    notes = [{"id": f"n{i}", "title": f"Note {i}", "body": "text"} for i in range(60)]
    (export / "notes.json").write_text(json.dumps(notes), encoding="utf-8")
    body = {"source": "workspace", "workspace": "work", "path": "old-export"}

    started = client.post("/api/v2/imports", json=body, headers=AUTH)
    assert started.status_code == 202 and started.json()["status"] == "queued"
    assert client.post("/api/v2/imports", json=body, headers=AUTH).json()["id"] == started.json()["id"]

    real_progress = JobContext.progress

    def user_cancels_at_item_40(job, done, total=None, message=""):
        if done == 40:
            assert client.post(f"/api/v2/jobs/{job.info.id}/cancel", headers=AUTH).status_code == 200
        real_progress(job, done, total, message)

    monkeypatch.setattr(JobContext, "progress", user_cancels_at_item_40)
    ctx.worker.run_until_idle()
    job = client.get(f"/api/v2/jobs/{started.json()['id']}", headers=AUTH).json()
    assert job["status"] == "cancelled"
    kept = client.get("/api/v2/notes?limit=200", headers=AUTH).json()["items"]
    assert 0 < len(kept) < 60                                          # what was saved before the cancel stays

    monkeypatch.setattr(JobContext, "progress", real_progress)
    again = client.post("/api/v2/imports", json=body, headers=AUTH).json()
    ctx.worker.run_until_idle()
    assert client.get(f"/api/v2/jobs/{again['id']}", headers=AUTH).json()["status"] == "done"
    assert len(client.get("/api/v2/notes?limit=200", headers=AUTH).json()["items"]) == 60    # no duplicates
    progress = [u for u in ctx.feed.recent({"jobs"}) if u["data"].get("done")]
    assert progress and progress[0]["data"]["kind"] == "import.seed"


def test_imports_stay_inside_the_boundary(setup):
    client, _, _ = setup
    body = {"source": "workspace", "workspace": "work", "path": "../accountant"}
    assert client.post("/api/v2/imports", json=body, headers=AUTH).json()["error"]["code"] == "path_not_available"


# ---- schedules, briefing and jobs through the API ---------------------------------------------

def test_schedules_reminders_and_the_briefing_through_the_api(setup):
    client, ctx, _ = setup
    future = (utc_now() + timedelta(days=1)).strftime("%Y-%m-%dT07:00:00")
    r = client.post("/api/v2/schedules", headers=AUTH, json={
        "kind": "daily_briefing", "name": "Morning", "start": future, "rrule": "FREQ=DAILY"})
    assert r.status_code == 201 and r.json()["next_run_local"].startswith(future)
    briefing_id = r.json()["id"]
    bad = client.post("/api/v2/schedules", headers=AUTH, json={
        "kind": "reminder", "name": "x", "start": "2020-01-01T07:00:00"})
    assert bad.status_code == 400 and "already passed" in bad.json()["error"]["message"]
    assert client.post("/api/v2/schedules", headers=AUTH, json={
        "kind": "reminder", "name": "x", "start": future, "rrule": "FREQ=SOMETIMES"}).status_code == 400

    assert client.get("/api/v2/briefing/latest", headers=AUTH).status_code == 404
    client.post("/api/v2/tasks", json={"title": "Pay rent", "due": future + "+00:00"}, headers=AUTH)
    ctx.worker.run_until_idle(utc_now() + timedelta(days=1, hours=1))
    latest = client.get("/api/v2/briefing/latest", headers=AUTH).json()
    assert "Calendar for" in latest["text"] and latest["job_id"]
    runs = client.get(f"/api/v2/schedules/{briefing_id}/runs", headers=AUTH).json()["items"]
    assert [j["status"] for j in runs] == ["done"]

    paused = client.patch(f"/api/v2/schedules/{briefing_id}", json={"enabled": False}, headers=AUTH).json()
    assert paused["enabled"] is False and paused["next_run"] is None
    assert client.delete(f"/api/v2/schedules/{briefing_id}", headers=AUTH).status_code == 204
    assert client.get(f"/api/v2/schedules/{briefing_id}", headers=AUTH).status_code == 404


def test_hook_deliveries_are_retried_then_given_up_and_visible(setup):
    client, ctx, _ = setup
    task = client.post("/api/v2/tasks", json={"title": "Ship it"}, headers=AUTH).json()
    client.patch(f"/api/v2/tasks/{task['id']}", json={"status": "done"}, headers=AUTH | {"If-Match": '"1"'})
    ctx.worker.run_until_idle()
    ctx.worker.run_until_idle(utc_now() + timedelta(seconds=5))             # the retry of the broken hook
    deliveries = client.get("/api/v2/hooks/deliveries", headers=AUTH).json()
    assert sorted((d["hook"], d["status"]) for d in deliveries) == [
        ("broken", "failed"), ("broken", "failed"), ("logger", "ok")]
    dead = client.get("/api/v2/jobs?status=dead", headers=AUTH).json()["items"]
    assert len(dead) == 1 and dead[0]["payload"]["hook"] == "broken" and "gave up after 2" in dead[0]["reason"]
    assert client.post(f"/api/v2/jobs/{dead[0]['id']}/retry", headers=AUTH).json()["status"] == "queued"
    done = client.get("/api/v2/jobs?status=done", headers=AUTH).json()["items"][0]
    refused = client.post(f"/api/v2/jobs/{done['id']}/cancel", headers=AUTH)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "invalid_state"


def test_queue_overview_and_pausing_a_kind_live(setup):
    client, _, _ = setup
    r = client.patch("/api/v2/settings", json={"paused_job_kinds": ["import.seed"]}, headers=AUTH)
    assert r.status_code == 200
    overview = client.get("/api/v2/queue", headers=AUTH).json()
    assert overview["paused_kinds"] == ["import.seed"] and overview["limiter"]["limit"] == 2
    rules = {k["name"]: k["missed"] for k in overview["kinds"]}
    assert rules["reminder"] == "run_late" and rules["daily_briefing"] == "merge" and rules["event_alerts"] == "drop"
    bad = client.patch("/api/v2/settings", json={"paused_job_kinds": ["nonsense"]}, headers=AUTH)
    assert bad.status_code == 422


# ---- streaming --------------------------------------------------------------------------------

def test_the_briefing_streams_bit_by_bit(setup):
    client, _, _ = setup
    r = client.get("/api/v2/briefing/stream?pace_ms=0", headers=AUTH)
    assert r.headers["content-type"].startswith("text/event-stream") and r.headers["x-stream-id"]
    events = [block for block in r.text.split("\n\n") if block]
    assert events[0].startswith("event: start") and events[-1].startswith("event: end")
    chunks = [json.loads(e.split("data: ", 1)[1])["text"] for e in events if e.startswith("event: chunk")]
    assert len(chunks) > 5 and "Calendar for" in "".join(chunks)
    assert '"reason": "complete"' in events[-1]


def test_a_stream_can_be_stopped_by_the_client(setup):
    client, _, _ = setup
    result = {}
    reader = threading.Thread(target=lambda: result.update(
        text=client.get("/api/v2/briefing/stream?pace_ms=100", headers=AUTH).text))
    reader.start()
    deadline = time.monotonic() + 5
    while not streams.open_ids() and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.25)                                                       # a few words arrive...
    stream_id = streams.open_ids()[0]
    assert client.post(f"/api/v2/streams/{stream_id}/stop", headers=AUTH).status_code == 200
    reader.join(5)
    assert '"reason": "stopped"' in result["text"]
    assert client.post(f"/api/v2/streams/{stream_id}/stop", headers=AUTH).status_code == 404


def test_streaming_stops_when_the_client_goes_away(settings):
    class LeavingClient:
        calls = 0

        async def is_disconnected(self):
            self.calls += 1
            return self.calls > 2                                            # gone after two pieces

    registry = StreamRegistry()
    stream_id, stop = registry.open()

    async def collect():
        return [e async for e in sse_events(LeavingClient(), stream_id, stop, (f"w{i} " for i in range(100)),
                                            0, registry, "test")]

    events = asyncio.run(collect())
    assert sum(e.startswith("event: chunk") for e in events) == 2
    assert '"reason": "client_left"' in events[-1] and registry.open_ids() == []


# ---- the live progress feed --------------------------------------------------------------------

def test_one_feed_shows_everything_and_needs_the_token(setup):
    client, ctx, _ = setup
    with pytest.raises((WebSocketDisconnect, WebSocketDenialResponse)):          # refused before it opens
        with client.websocket_connect("ws://127.0.0.1/api/v2/feed") as ws:
            ws.receive_json()
    with client.websocket_connect("ws://127.0.0.1/api/v2/feed?topics=jobs,uploads", headers=AUTH) as ws:
        client.post("/api/v2/imports", json={"source": "seed"}, headers=AUTH)
        start_upload(client, b"hello", "hi.txt")
        topics = {ws.receive_json()["topic"], ws.receive_json()["topic"]}
        assert topics == {"jobs", "uploads"}
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"
    # a browser cannot send headers on a WebSocket: the token may come as a sub-protocol;
    # and a client that reconnects asks for what it missed
    with client.websocket_connect("ws://127.0.0.1/api/v2/feed?since=0", subprotocols=["bearer", TOKEN]) as ws:
        assert ws.receive_json()["seq"] == 1


# ---- staying responsive -------------------------------------------------------------------------

running_now, most_at_once = 0, 0
lock = threading.Lock()


def _slow(job):
    global running_now, most_at_once
    with lock:
        running_now += 1
        most_at_once = max(most_at_once, running_now)
    time.sleep(0.2)
    with lock:
        running_now -= 1


register(JobKind("test.slow", _slow, priority=9))


def test_a_burst_of_jobs_does_not_block_the_user(isolated, tmp_path, monkeypatch):
    monkeypatch.setenv("DA_API_TOKEN", TOKEN)
    app = create_app(init_settings(env_file=None))              # background ON, as with `assistant serve`
    ctx = app.state.ctx
    with TestClient(app, base_url="http://127.0.0.1") as client:
        with ctx.unit_of_work() as svc:
            for _ in range(12):
                ctx.queue.enqueue(svc.store.session, "test.slow")
        slowest = 0.0
        for _ in range(10):
            t = time.perf_counter()
            assert client.get("/api/v2/tasks", headers=AUTH).status_code == 200
            slowest = max(slowest, time.perf_counter() - t)
            time.sleep(0.05)
        deadline = time.monotonic() + 15
        while ctx.queue.counts().get("done", {}).get("test.slow", 0) < 12 and time.monotonic() < deadline:
            time.sleep(0.05)
    assert ctx.queue.counts()["done"]["test.slow"] == 12
    assert most_at_once == 2                                    # the limiter held (max_background_jobs=2)
    assert slowest < 0.5, f"a request took {slowest:.2f}s while jobs were running"
    ctx.engine.dispose()
