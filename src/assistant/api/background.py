"""M4 endpoints (v2 only): jobs, schedules, uploads, imports, the briefing,
streaming, the live progress feed and the cache.

v1 is frozen: new features are added to v2 only (docs/M3-design.md, versioning).

Slow work never runs inside a request: the request records a job and returns
202 Accepted with the job; the worker does the work; the feed shows progress.
"""
import asyncio
import re
import secrets
from zoneinfo import ZoneInfo
from datetime import date

from fastapi import APIRouter, Depends, Header, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from assistant.api import schemas as s
from assistant.api.routes import ctx_of, dump, require_token
from assistant.api.streaming import StreamRegistry, stream_text
from assistant.briefing import briefing_for
from assistant.boundary import Boundary
from assistant.domain import utc_now
from assistant.jobs import KINDS
from assistant.models import JobRow
from assistant.observability import obs
from assistant.repository import DataError, NotFoundError

streams = StreamRegistry()


def page(items: list[dict], limit: int, offset: int) -> dict:
    return {"items": items, "limit": limit, "offset": offset,
            "next_offset": offset + limit if len(items) == limit else None}


def build_background_router() -> APIRouter:
    router = APIRouter(prefix="/api/v2", dependencies=[Depends(require_token)])

    # ---- jobs and the queue ------------------------------------------------

    @router.get("/jobs", response_model=s.Page[s.JobRead], tags=["jobs"])
    def list_jobs(request: Request, status: str | None = None, kind: str | None = None,
                  limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)):
        jobs = ctx_of(request).queue.list(status, kind, None, limit, offset)
        return page([dump(s.JobRead, j) for j in jobs], limit, offset)

    @router.get("/jobs/{job_id}", response_model=s.JobRead, tags=["jobs"])
    def get_job(job_id: int, request: Request):
        return dump(s.JobRead, ctx_of(request).queue.get(job_id))

    @router.post("/jobs/{job_id}/cancel", response_model=s.JobRead, tags=["jobs"])
    def cancel_job(job_id: int, request: Request):
        """Waiting job: cancelled at once. Running job: stops at its next safe point."""
        return dump(s.JobRead, ctx_of(request).queue.cancel(job_id))

    @router.post("/jobs/{job_id}/retry", response_model=s.JobRead, tags=["jobs"])
    def retry_job(job_id: int, request: Request):
        """Give a dead, cancelled or dropped job a fresh start."""
        return dump(s.JobRead, ctx_of(request).queue.retry(job_id))

    @router.get("/queue", tags=["jobs"])
    def queue_state(request: Request) -> dict:
        """What everything is doing: counts per status and kind, what runs now, what is paused."""
        ctx = ctx_of(request)
        return {"counts": ctx.queue.counts(), "limiter": ctx.limiter.snapshot(),
                "paused_kinds": ctx.settings.paused_job_kinds, "next_due": ctx.queue.next_due(),
                "kinds": [{"name": k.name, "priority": k.priority, "max_running": k.max_running,
                           "missed": k.missed, "missed_why": k.missed_why} for k in KINDS.values()]}

    # ---- imports -----------------------------------------------------------

    @router.post("/imports", status_code=202, response_model=s.JobRead, tags=["jobs"])
    def start_import(payload: s.ImportCreate, request: Request):
        """Start a (long) import in the background. Cancel it with POST /jobs/{id}/cancel."""
        ctx = ctx_of(request)
        if payload.source == "workspace":
            settings = ctx.settings
            if not payload.workspace:
                raise DataError("give the workspace to import from")
            Boundary(settings.workspaces, settings.include_hidden_files).resolve(payload.workspace, payload.path)
        key = f"import:{payload.source}:{payload.workspace or ''}:{payload.path}"
        with Session(ctx.engine) as session, session.begin():
            job = ctx.queue.enqueue(session, "import.seed", payload.model_dump(), dedupe_key=key)
            job_id = job.id
        return dump(s.JobRead, ctx.queue.get(job_id))

    # ---- schedules ---------------------------------------------------------

    @router.post("/schedules", status_code=201, response_model=s.ScheduleRead, tags=["schedules"])
    def create_schedule(payload: s.ScheduleCreate, request: Request):
        data = {"text": payload.text} if payload.kind == "reminder" else {}
        return ctx_of(request).scheduler.create(payload.kind, payload.name, payload.start, payload.timezone,
                                                payload.rrule, data)

    @router.get("/schedules", response_model=list[s.ScheduleRead], tags=["schedules"])
    def list_schedules(request: Request):
        return ctx_of(request).scheduler.list()

    @router.get("/schedules/{schedule_id}", response_model=s.ScheduleRead, tags=["schedules"])
    def get_schedule(schedule_id: str, request: Request):
        return ctx_of(request).scheduler.get(schedule_id)

    @router.patch("/schedules/{schedule_id}", response_model=s.ScheduleRead, tags=["schedules"])
    def pause_or_resume_schedule(schedule_id: str, payload: s.ScheduleUpdate, request: Request):
        return ctx_of(request).scheduler.set_enabled(schedule_id, payload.enabled)

    @router.delete("/schedules/{schedule_id}", status_code=204, tags=["schedules"])
    def delete_schedule(schedule_id: str, request: Request):
        ctx_of(request).scheduler.delete(schedule_id)
        return Response(status_code=204)

    @router.get("/schedules/{schedule_id}/runs", response_model=s.Page[s.JobRead], tags=["schedules"])
    def schedule_runs(schedule_id: str, request: Request,
                      limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)):
        """Everything this schedule did: ran, ran late, merged, dropped (and why)."""
        ctx = ctx_of(request)
        ctx.scheduler.get(schedule_id)
        jobs = ctx.queue.list(None, None, schedule_id, limit, offset)
        return page([dump(s.JobRead, j) for j in jobs], limit, offset)

    # ---- uploads -----------------------------------------------------------

    @router.post("/uploads", status_code=201, response_model=s.UploadRead, tags=["uploads"])
    def start_upload(payload: s.UploadCreate, request: Request):
        return ctx_of(request).uploads.start(payload.workspace, payload.folder, payload.filename,
                                             payload.size, payload.sha256)

    @router.get("/uploads/{upload_id}", response_model=s.UploadRead, tags=["uploads"])
    def upload_status(upload_id: str, request: Request):
        """How much has arrived ("received"): after an interruption, continue from there."""
        return ctx_of(request).uploads.status(upload_id)

    @router.put("/uploads/{upload_id}", response_model=s.UploadRead, tags=["uploads"])
    async def upload_piece(upload_id: str, request: Request,
                           upload_offset: str = Header(..., alias="Upload-Offset")):
        """Send the next piece as the raw body (application/octet-stream)."""
        if not re.fullmatch(r"\d{1,15}", upload_offset):
            raise DataError("Upload-Offset must be a number of bytes")
        data = await request.body()
        # Writing and fsync-ing a file blocks: do it in a worker thread, never on the event loop.
        return await run_in_threadpool(ctx_of(request).uploads.receive, upload_id, int(upload_offset), data)

    @router.delete("/uploads/{upload_id}", response_model=s.UploadRead, tags=["uploads"])
    def abort_upload(upload_id: str, request: Request):
        return ctx_of(request).uploads.abort(upload_id)

    # ---- the daily briefing and streaming ----------------------------------

    @router.get("/briefing/latest", tags=["briefing"])
    def latest_briefing(request: Request) -> dict:
        """The most recent briefing made by the schedule (waiting for you in the morning)."""
        with Session(ctx_of(request).engine) as session:
            row = session.scalar(select(JobRow).where(JobRow.kind == "daily_briefing", JobRow.status == "done")
                                 .order_by(JobRow.finished_at.desc()).limit(1))
            if row is None:
                raise NotFoundError("no briefing has been made yet; schedule one with POST /api/v2/schedules")
            return row.result | {"job_id": row.id, "made_at": row.finished_at.isoformat()}

    @router.get("/briefing/stream", tags=["briefing"])
    async def stream_briefing(request: Request, day: date | None = Query(None, alias="date"),
                              pace_ms: int = Query(30, ge=0, le=1000)):
        """Today's briefing, sent word by word (Server-Sent Events). Close the connection, or
        POST /api/v2/streams/{stream_id}/stop, to stop it."""
        ctx = ctx_of(request)

        def build() -> str:
            today = day or utc_now().astimezone(ZoneInfo(ctx.settings.timezone)).date()
            with ctx.unit_of_work() as svc:
                return briefing_for(ctx, svc, today)["text"]

        text = await run_in_threadpool(build)       # database work: off the event loop
        return stream_text(request, streams, "briefing", re.findall(r"\S+\s*", text), pace_ms / 1000)

    @router.post("/streams/{stream_id}/stop", tags=["briefing"])
    def stop_stream(stream_id: str) -> dict:
        if not streams.stop(stream_id):
            raise NotFoundError("no open stream with that id (it may have finished)")
        return {"stream_id": stream_id, "stopping": True}

    # ---- cache -------------------------------------------------------------

    @router.get("/cache", tags=["meta"])
    def cache_stats(request: Request) -> dict:
        return ctx_of(request).cache.stats()

    return router


# ---- the live progress feed (WebSocket) ---------------------------------------

def _token_from(websocket: WebSocket) -> tuple[str, str | None]:
    """The token from 'Authorization: Bearer ...' or, for browsers (which cannot set
    headers on a WebSocket), from the sub-protocols "bearer, <token>"."""
    auth = websocket.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip(), None
    protocols = [p.strip() for p in websocket.headers.get("sec-websocket-protocol", "").split(",")]
    if len(protocols) == 2 and protocols[0] == "bearer":
        return protocols[1], "bearer"
    return "", None


def build_feed_router() -> APIRouter:
    router = APIRouter()

    @router.websocket("/api/v2/feed")
    async def feed(websocket: WebSocket, topics: str = "", since: int | None = None):
        """One connection, updates about everything: jobs, uploads, reminders, alerts, briefing.

        ?topics=jobs,uploads  only these topics.   ?since=512  first resend what came after #512.
        Each message: {"seq", "topic", "at", "data"}. Send {"type": "ping"} to get {"type": "pong"}.
        """
        ctx = websocket.app.state.ctx
        given, subprotocol = _token_from(websocket)
        expected = ctx.settings.api_token.get_secret_value()
        if not secrets.compare_digest(given.encode(), expected.encode()):
            await websocket.close(code=1008)           # policy violation: no or wrong token
            return
        await websocket.accept(subprotocol=subprotocol)
        run = obs.detached_run("ws.feed")
        wanted = {t.strip() for t in topics.split(",") if t.strip()}
        sub = ctx.feed.subscribe(asyncio.get_running_loop(), wanted, since)
        obs.record_to(run, "feed.connect", details={"topics": sorted(wanted), "since": since})
        sent = 0

        async def listen_to_client():
            while True:
                message = await websocket.receive_json()
                if isinstance(message, dict) and message.get("type") == "ping":
                    await websocket.send_json({"type": "pong", "last_seq": ctx.feed.last_seq})

        listener = asyncio.create_task(listen_to_client())
        try:
            for update in sub.backlog:
                await websocket.send_json(update)
                sent += 1
            while not listener.done():
                getter = asyncio.create_task(sub.next())
                done, _ = await asyncio.wait({getter, listener}, return_when=asyncio.FIRST_COMPLETED)
                if getter not in done:
                    getter.cancel()
                    break
                update = getter.result()
                if sub.lagged:
                    update = update | {"lagged": True}   # you missed some; GET /queue for the full picture
                    sub.lagged = False
                await websocket.send_json(update)
                sent += 1
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            listener.cancel()
            ctx.feed.unsubscribe(sub)
            obs.record_to(run, "feed.disconnect", details={"sent": sent})

    return router
