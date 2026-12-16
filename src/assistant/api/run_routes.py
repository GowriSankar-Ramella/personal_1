"""M7 endpoints (v2): multi-step runs, meetings and commitments, presentations, long-term memory.

Runs
  GET    /api/v2/runs/kinds                       meeting / presentation / email, with what each does
  POST   /api/v2/runs/{kind}                      {input, options?, force?} -> 202 (or 200 + duplicate)
  GET    /api/v2/runs                             ?kind=&status=
  GET    /api/v2/runs/{id}                        status, result, error, cost
  GET    /api/v2/runs/{id}/steps                  every saved step: what ran, what changed
  GET    /api/v2/runs/{id}/steps/{step_id}        the whole state at that step
  POST   /api/v2/runs/{id}/cancel
  POST   /api/v2/runs/{id}/resume                 continue from the last saved step
  POST   /api/v2/runs/{id}/replay                 {step_id?, options?} -> a new run (dry run by default)
  POST   /api/v2/runs/{id}/branch                 {step_id, changes, options?} -> a new run with changed state
  GET    /api/v2/runs/compare?a=&b=               two results side by side
  GET    /api/v2/runs/{id}/artifact               the presentation's HTML file
  Progress: the live feed (WebSocket /api/v2/feed?topics=runs,commitments,memory).

Meetings
  GET    /api/v2/meetings  ·  GET /api/v2/meetings/trends  ·  GET /api/v2/meetings/{id}
  GET    /api/v2/commitments                      ?status=open|done|dropped|all&owner=
  POST   /api/v2/commitments/{id}/close           {status: done|dropped, note}

Presentations
  GET    /api/v2/presentations/templates  ·  GET /api/v2/presentations/brands

Memory
  GET    /api/v2/memory                           ?status=&all=true
  GET    /api/v2/memory/overview                  what it knows at a glance: by status, kind, origin; conflicts
  POST   /api/v2/memory                           {content, key?, kind?, expires_at?}
  GET    /api/v2/memory/{id}                      the memory and WHY it is believed
  PATCH  /api/v2/memory/{id}                      {content?, key?, kind?, expires_at?}: a correction
  POST   /api/v2/memory/{id}/confirm
  DELETE /api/v2/memory/{id}                      ?never_keep=true: removed for good and not learned again
  POST   /api/v2/memory/maintain                  -> 202: merge, expire, mark stale, check documents
"""
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from assistant.api.routes import ctx_of, require_token
from assistant.repository import DataError, NotFoundError
from assistant.runs import meeting as meetings
from assistant.runs.engine import DEFINITIONS
from assistant.runs.slides import list_brands, list_templates


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunIn(_In):
    input: dict[str, Any]
    options: dict[str, Any] = {}
    force: bool = False


class ReplayIn(_In):
    step_id: str | None = None
    options: dict[str, Any] = {}


class BranchIn(_In):
    step_id: str
    changes: dict[str, Any] = Field(min_length=1)
    options: dict[str, Any] = {}


class CloseIn(_In):
    status: str = "done"
    note: str = Field(default="", max_length=500)


class MemoryIn(_In):
    content: str = Field(min_length=1, max_length=5000)
    key: str = Field(default="", max_length=200)
    kind: str = Field(default="fact", pattern="^(fact|preference|instruction)$")
    expires_at: AwareDatetime | None = None


class MemoryPatch(_In):
    content: str | None = Field(default=None, min_length=1, max_length=5000)
    key: str | None = Field(default=None, max_length=200)
    kind: str | None = Field(default=None, pattern="^(fact|preference|instruction)$")
    expires_at: AwareDatetime | None = None


OPTIONS = {"dry_run", "model", "variant"}


def _options(options: dict) -> dict:
    unknown = set(options) - OPTIONS
    if unknown:
        raise DataError(f"unknown option(s) {sorted(unknown)}; allowed: {sorted(OPTIONS)}")
    return options


def build_runs_router() -> APIRouter:
    router = APIRouter(prefix="/api/v2", dependencies=[Depends(require_token)], tags=["runs"])

    # ---- runs ----

    @router.get("/runs/kinds")
    def kinds() -> list[dict]:
        return [{"kind": d.kind, "does": d.describe} for d in DEFINITIONS.values()]

    @router.get("/runs/compare")
    def compare(a: str, b: str, request: Request) -> dict:
        return ctx_of(request).runs.compare(a, b)

    @router.post("/runs/{kind}", status_code=202)
    def start(kind: str, payload: RunIn, request: Request):
        out = ctx_of(request).runs.start(kind, payload.input, payload.force, _options(payload.options))
        return JSONResponse(jsonable(out), status_code=200 if out["duplicate"] else 202)

    @router.get("/runs")
    def runs(request: Request, kind: str | None = None, status: str | None = None,
             limit: int = 50) -> list[dict]:
        return ctx_of(request).runs.list(kind, status, min(max(limit, 1), 500))

    @router.get("/runs/{run_id}")
    def get_run(run_id: str, request: Request) -> dict:
        return ctx_of(request).runs.get(run_id)

    @router.get("/runs/{run_id}/steps")
    def steps(run_id: str, request: Request) -> list[dict]:
        return ctx_of(request).runs.steps(run_id)

    @router.get("/runs/{run_id}/steps/{step_id}")
    def step(run_id: str, step_id: str, request: Request) -> dict:
        return ctx_of(request).runs.step_state(run_id, step_id)

    @router.post("/runs/{run_id}/cancel")
    def cancel(run_id: str, request: Request) -> dict:
        return ctx_of(request).runs.cancel(run_id)

    @router.post("/runs/{run_id}/resume", status_code=202)
    def resume(run_id: str, request: Request) -> dict:
        return ctx_of(request).runs.resume(run_id)

    @router.post("/runs/{run_id}/replay", status_code=202)
    def replay(run_id: str, payload: ReplayIn, request: Request) -> dict:
        return ctx_of(request).runs.replay(run_id, payload.step_id, _options(payload.options))

    @router.post("/runs/{run_id}/branch", status_code=202)
    def branch(run_id: str, payload: BranchIn, request: Request) -> dict:
        return ctx_of(request).runs.branch(run_id, payload.step_id, payload.changes, _options(payload.options))

    @router.get("/runs/{run_id}/artifact", response_class=HTMLResponse)
    def artifact(run_id: str, request: Request) -> Response:
        run = ctx_of(request).runs.get(run_id)
        path = (run.get("result") or {}).get("artifact")
        if not path:
            raise NotFoundError(f"run {run_id} has no file (yet)")
        from pathlib import Path
        return HTMLResponse(Path(path).read_text(encoding="utf-8"), headers={
            # the file is self-contained: nothing may be loaded from anywhere else
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                       "script-src 'unsafe-inline'; img-src data:"})

    # ---- meetings and commitments ----

    @router.get("/meetings")
    def meeting_list(request: Request) -> list[dict]:
        return meetings.list_meetings(ctx_of(request))

    @router.get("/meetings/trends")
    def trends(request: Request) -> dict:
        ctx = ctx_of(request)
        with ctx.unit_of_work() as svc:
            meetings.sync_commitments(svc)
            return meetings.meeting_trends(svc.store.session)

    @router.get("/meetings/{meeting_id}")
    def meeting(meeting_id: str, request: Request) -> dict:
        return meetings.get_meeting(ctx_of(request), meeting_id)

    @router.get("/commitments")
    def commitments(request: Request, status: str = "open", owner: str | None = None) -> list[dict]:
        return meetings.list_commitments(ctx_of(request), None if status == "all" else status, owner)

    @router.post("/commitments/{commitment_id}/close")
    def close(commitment_id: str, payload: CloseIn, request: Request) -> dict:
        return meetings.close_commitment(ctx_of(request), commitment_id, payload.note, payload.status)

    # ---- presentations ----

    @router.get("/presentations/templates")
    def templates() -> list[dict]:
        return list_templates()

    @router.get("/presentations/brands")
    def brands(request: Request) -> list[str]:
        return list_brands(ctx_of(request).settings.flows_dir / "brands")

    # ---- memory ----

    @router.get("/memory")
    def memories(request: Request, status: str | None = None, all: bool = False) -> list[dict]:
        return ctx_of(request).memory.list(status, include_hidden=all)

    @router.get("/memory/overview")
    def overview(request: Request) -> dict:
        return ctx_of(request).memory.overview()

    @router.post("/memory", status_code=201)
    def remember(payload: MemoryIn, request: Request) -> dict:
        return ctx_of(request).memory.remember(payload.content, payload.key, payload.kind, "user",
                                               payload.expires_at)

    @router.post("/memory/maintain", status_code=202)
    def maintain(request: Request) -> dict:
        ctx = ctx_of(request)
        with Session(ctx.engine) as session, session.begin():
            job = ctx.queue.enqueue(session, "memory.maintain", {}, dedupe_key="memory.maintain",
                                    reason="asked for", priority=7)
            job_id = job.id
        return ctx.queue.get(job_id)

    @router.get("/memory/{memory_id}")
    def explain(memory_id: str, request: Request) -> dict:
        return ctx_of(request).memory.explain(memory_id)

    @router.patch("/memory/{memory_id}")
    def correct(memory_id: str, payload: MemoryPatch, request: Request) -> dict:
        return ctx_of(request).memory.correct(memory_id, payload.content, "user", key=payload.key,
                                              kind=payload.kind, expires_at=payload.expires_at)

    @router.post("/memory/{memory_id}/confirm")
    def confirm(memory_id: str, request: Request) -> dict:
        return ctx_of(request).memory.confirm(memory_id)

    @router.delete("/memory/{memory_id}")
    def forget(memory_id: str, request: Request, never_keep: bool = False) -> dict:
        return ctx_of(request).memory.forget(memory_id, never_keep)

    return router


def jsonable(value):
    from fastapi.encoders import jsonable_encoder
    return jsonable_encoder(value)


__all__ = ["build_runs_router"]
