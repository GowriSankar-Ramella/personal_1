"""The HTTP endpoints. They only translate HTTP <-> service calls; the rules
live in services.py.

build_router(1) and build_router(2) make the two API versions. They share
every endpoint; v2 differs in ONE way: lists come back as a page object
{"items": [...], "limit", "offset", "next_offset"} instead of a bare list.

Conventions:
  - Reads return an `ETag` header: the record's version, e.g. "3".
  - Changes (PATCH, DELETE, restores of versions) REQUIRE `If-Match: "3"`:
    proof that the caller is changing what it last saw (stale tab => 409).
  - Creating accepts `Idempotency-Key` so a retried request is done once.
"""
import secrets
from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select

from assistant.api import schemas as s
from assistant.api.idempotency import idempotent
from assistant.config import RELOADABLE, save_config_value
from assistant.models import HookDeliveryRow
from assistant.repository import DataError
from assistant.services import PreconditionRequired

_bearer = HTTPBearer(auto_error=False, description="The API token from your .env (DA_API_TOKEN)")

# Settings that may be changed through the API. Workspaces and hooks are left
# out on purpose: widening the boundary or adding a command to run must be a
# deliberate edit of config.json, not something a leaked token can do.
API_SETTINGS = RELOADABLE - {"workspaces", "include_hidden_files", "hooks",
                             # Models are changed through /api/v2/llm/... , which CHECKS the change first.
                             "default_model", "assistant_models", "llm_fallback_models"}


def ctx_of(request: Request):
    return request.app.state.ctx


def require_token(request: Request, creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> None:
    expected = ctx_of(request).settings.api_token.get_secret_value()
    given = creds.credentials if creds else ""
    if not secrets.compare_digest(given.encode(), expected.encode()):   # constant time: no timing hints
        raise HTTPException(401, "missing or wrong API token", headers={"WWW-Authenticate": "Bearer"})


def version_from(if_match: str | None) -> int:
    if if_match is None:
        raise PreconditionRequired('send If-Match with the version you last read, e.g. If-Match: "3"')
    text = if_match.strip().removeprefix("W/").strip('"')
    if not text.isdigit():
        raise DataError('If-Match must be a record version such as "3"')
    return int(text)


def etag(record) -> dict:
    return {"ETag": f'"{record.version}"'}


def dump(model_cls, obj, **extra) -> dict:
    if isinstance(obj, dict):
        data = obj
    else:
        data = obj.model_dump() if hasattr(obj, "model_dump") else dict(obj.__dict__)
    return model_cls.model_validate(data | extra).model_dump(mode="json")


def occurrence(o) -> dict:
    return dump(s.OccurrenceRead, o, local_start=o.local_start().isoformat())


def event_out(event, clashes=()) -> dict:
    return dump(s.EventRead, event, clashes=[occurrence(c) for c in clashes])


def build_router(version: int) -> APIRouter:
    router = APIRouter(prefix=f"/api/v{version}", dependencies=[Depends(require_token)])

    def listing(read_cls, records, limit: int, offset: int):
        items = [dump(read_cls, r) for r in records]
        if version == 1:
            return items
        return {"items": items, "limit": limit, "offset": offset,
                "next_offset": offset + limit if len(items) == limit else None}

    def list_model(read_cls):
        return list[read_cls] if version == 1 else s.Page[read_cls]

    # ---- tasks -------------------------------------------------------------

    @router.post("/tasks", status_code=201, response_model=s.TaskRead, tags=["tasks"])
    def create_task(payload: s.TaskCreate, request: Request,
                    idempotency_key: str | None = Header(None, alias="Idempotency-Key")):
        with ctx_of(request).unit_of_work() as svc:
            def action():
                task = svc.tasks.create(**payload.model_dump())
                return 201, dump(s.TaskRead, task), etag(task)
            return idempotent(svc, request, idempotency_key, payload.model_dump_json(), action)

    @router.get("/tasks", response_model=list_model(s.TaskRead), tags=["tasks"])
    def list_tasks(request: Request, status: str | None = None, project_id: str | None = None,
                   limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
        with ctx_of(request).unit_of_work() as svc:
            return listing(s.TaskRead, svc.tasks.list(status, project_id, limit, offset), limit, offset)

    @router.get("/tasks/{task_id}", response_model=s.TaskRead, tags=["tasks"])
    def get_task(task_id: str, request: Request):
        with ctx_of(request).unit_of_work() as svc:
            task = svc.tasks.get(task_id)
        return JSONResponse(dump(s.TaskRead, task), headers=etag(task))

    @router.patch("/tasks/{task_id}", response_model=s.TaskRead, tags=["tasks"])
    def update_task(task_id: str, payload: s.TaskUpdate, request: Request,
                    if_match: str | None = Header(None, alias="If-Match"),
                    idempotency_key: str | None = Header(None, alias="Idempotency-Key")):
        expected = version_from(if_match)
        with ctx_of(request).unit_of_work() as svc:
            def action():
                task = svc.tasks.update(task_id, payload.model_dump(exclude_unset=True), expected)
                return 200, dump(s.TaskRead, task), etag(task)
            return idempotent(svc, request, idempotency_key, payload.model_dump_json(exclude_unset=True), action)

    @router.delete("/tasks/{task_id}", response_model=s.TaskRead, tags=["tasks"])
    def delete_task(task_id: str, request: Request, if_match: str | None = Header(None, alias="If-Match")):
        expected = version_from(if_match)
        with ctx_of(request).unit_of_work() as svc:
            task = svc.tasks.delete(task_id, expected)
        return JSONResponse(dump(s.TaskRead, task), headers=etag(task))

    @router.post("/tasks/{task_id}/restore", response_model=s.TaskRead, tags=["tasks"])
    def restore_task(task_id: str, request: Request):
        with ctx_of(request).unit_of_work() as svc:
            task = svc.tasks.restore(task_id)
        return JSONResponse(dump(s.TaskRead, task), headers=etag(task))

    @router.get("/tasks/{task_id}/history", response_model=list[s.HistoryRead], tags=["tasks"])
    def task_history(task_id: str, request: Request):
        with ctx_of(request).unit_of_work() as svc:
            return [dump(s.HistoryRead, h) for h in svc.tasks.history(task_id)]

    # ---- notes -------------------------------------------------------------

    @router.post("/notes", status_code=201, response_model=s.NoteRead, tags=["notes"])
    def create_note(payload: s.NoteCreate, request: Request,
                    idempotency_key: str | None = Header(None, alias="Idempotency-Key")):
        with ctx_of(request).unit_of_work() as svc:
            def action():
                note = svc.notes.create(**payload.model_dump())
                return 201, dump(s.NoteRead, note), etag(note)
            return idempotent(svc, request, idempotency_key, payload.model_dump_json(), action)

    @router.get("/notes", response_model=list_model(s.NoteRead), tags=["notes"])
    def list_notes(request: Request, project_id: str | None = None,
                   limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
        with ctx_of(request).unit_of_work() as svc:
            return listing(s.NoteRead, svc.notes.list(project_id, limit, offset), limit, offset)

    @router.get("/notes/{note_id}", response_model=s.NoteRead, tags=["notes"])
    def get_note(note_id: str, request: Request):
        with ctx_of(request).unit_of_work() as svc:
            note = svc.notes.get(note_id)
        return JSONResponse(dump(s.NoteRead, note), headers=etag(note))

    @router.patch("/notes/{note_id}", response_model=s.NoteRead, tags=["notes"])
    def update_note(note_id: str, payload: s.NoteUpdate, request: Request,
                    if_match: str | None = Header(None, alias="If-Match"),
                    idempotency_key: str | None = Header(None, alias="Idempotency-Key")):
        expected = version_from(if_match)
        with ctx_of(request).unit_of_work() as svc:
            def action():
                note = svc.notes.update(note_id, payload.model_dump(exclude_unset=True), expected)
                return 200, dump(s.NoteRead, note), etag(note)
            return idempotent(svc, request, idempotency_key, payload.model_dump_json(exclude_unset=True), action)

    @router.delete("/notes/{note_id}", response_model=s.NoteRead, tags=["notes"])
    def delete_note(note_id: str, request: Request, if_match: str | None = Header(None, alias="If-Match")):
        expected = version_from(if_match)
        with ctx_of(request).unit_of_work() as svc:
            note = svc.notes.delete(note_id, expected)
        return JSONResponse(dump(s.NoteRead, note), headers=etag(note))

    @router.post("/notes/{note_id}/restore", response_model=s.NoteRead, tags=["notes"])
    def restore_note(note_id: str, request: Request):
        with ctx_of(request).unit_of_work() as svc:
            note = svc.notes.restore(note_id)
        return JSONResponse(dump(s.NoteRead, note), headers=etag(note))

    @router.get("/notes/{note_id}/history", response_model=list[s.HistoryRead], tags=["notes"])
    def note_history(note_id: str, request: Request):
        with ctx_of(request).unit_of_work() as svc:
            return [dump(s.HistoryRead, h) for h in svc.notes.history(note_id)]

    @router.get("/notes/{note_id}/versions/{number}", response_model=s.NoteRead, tags=["notes"])
    def note_version(note_id: str, number: int, request: Request):
        with ctx_of(request).unit_of_work() as svc:
            return dump(s.NoteRead, svc.notes.get_version(note_id, number))

    @router.post("/notes/{note_id}/versions/{number}/restore", response_model=s.NoteRead, tags=["notes"])
    def restore_note_version(note_id: str, number: int, request: Request,
                             if_match: str | None = Header(None, alias="If-Match")):
        expected = version_from(if_match)
        with ctx_of(request).unit_of_work() as svc:
            note = svc.notes.restore_version(note_id, number, expected)
        return JSONResponse(dump(s.NoteRead, note), headers=etag(note))

    # ---- calendar ----------------------------------------------------------

    @router.post("/events", status_code=201, response_model=s.EventRead, tags=["calendar"])
    def create_event(payload: s.EventCreate, request: Request,
                     idempotency_key: str | None = Header(None, alias="Idempotency-Key")):
        with ctx_of(request).unit_of_work() as svc:
            def action():
                event, clashes = svc.calendar.create(**payload.model_dump())
                return 201, event_out(event, clashes), etag(event)
            return idempotent(svc, request, idempotency_key, payload.model_dump_json(), action)

    @router.get("/events/{event_id}", response_model=s.EventRead, tags=["calendar"])
    def get_event(event_id: str, request: Request):
        with ctx_of(request).unit_of_work() as svc:
            event = svc.calendar.get(event_id)
        return JSONResponse(event_out(event), headers=etag(event))

    @router.patch("/events/{event_id}", response_model=s.EventRead, tags=["calendar"])
    def update_event(event_id: str, payload: s.EventUpdate, request: Request,
                     if_match: str | None = Header(None, alias="If-Match"),
                     idempotency_key: str | None = Header(None, alias="Idempotency-Key")):
        expected = version_from(if_match)
        with ctx_of(request).unit_of_work() as svc:
            def action():
                event, clashes = svc.calendar.update(event_id, payload.model_dump(exclude_unset=True), expected)
                return 200, event_out(event, clashes), etag(event)
            return idempotent(svc, request, idempotency_key, payload.model_dump_json(exclude_unset=True), action)

    @router.delete("/events/{event_id}", response_model=s.EventRead, tags=["calendar"])
    def delete_event(event_id: str, request: Request, if_match: str | None = Header(None, alias="If-Match")):
        expected = version_from(if_match)
        with ctx_of(request).unit_of_work() as svc:
            event = svc.calendar.delete(event_id, expected)
        return JSONResponse(event_out(event), headers=etag(event))

    @router.post("/events/{event_id}/restore", response_model=s.EventRead, tags=["calendar"])
    def restore_event(event_id: str, request: Request):
        with ctx_of(request).unit_of_work() as svc:
            event = svc.calendar.restore(event_id)
        return JSONResponse(event_out(event), headers=etag(event))

    @router.post("/events/{event_id}/occurrences/cancel", response_model=s.EventRead, tags=["calendar"])
    def cancel_occurrence(event_id: str, payload: s.OccurrenceCancel, request: Request,
                          if_match: str | None = Header(None, alias="If-Match")):
        expected = version_from(if_match)
        with ctx_of(request).unit_of_work() as svc:
            event = svc.calendar.cancel_occurrence(event_id, payload.original_start, expected)
        return JSONResponse(event_out(event), headers=etag(event))

    @router.post("/events/{event_id}/occurrences/move", response_model=s.EventRead, tags=["calendar"])
    def move_occurrence(event_id: str, payload: s.OccurrenceMove, request: Request,
                        if_match: str | None = Header(None, alias="If-Match")):
        expected = version_from(if_match)
        with ctx_of(request).unit_of_work() as svc:
            event, clashes = svc.calendar.move_occurrence(event_id, payload.original_start, payload.start,
                                                          payload.end, expected)
        return JSONResponse(event_out(event, clashes), headers=etag(event))

    @router.get("/calendar", response_model=list_model(s.OccurrenceRead), tags=["calendar"])
    def calendar(request: Request, start: datetime, end: datetime,
                 limit: int = Query(500, ge=1, le=2000), offset: int = Query(0, ge=0)):
        with ctx_of(request).unit_of_work() as svc:
            found = svc.calendar.occurrences(start, end)[offset:offset + limit]
        items = [occurrence(o) for o in found]
        if version == 1:
            return items
        return {"items": items, "limit": limit, "offset": offset,
                "next_offset": offset + limit if len(items) == limit else None}

    # ---- search ------------------------------------------------------------

    @router.get("/search", response_model=list[s.SearchHitRead], tags=["search"])
    def search(request: Request, q: str = Query(min_length=1, max_length=500),
               kind: list[str] | None = Query(None), limit: int = Query(20, ge=1, le=100)):
        with ctx_of(request).unit_of_work() as svc:
            return [dump(s.SearchHitRead, h) for h in svc.search(q, kinds=kind, limit=limit)]

    # ---- files (always inside the access boundary) ---------------------------

    @router.get("/files", response_model=list[str], tags=["files"])
    def workspaces(request: Request):
        with ctx_of(request).unit_of_work() as svc:
            return svc.files.workspaces()

    @router.get("/files/{workspace}", response_model=list[s.FileEntryRead], tags=["files"])
    def list_files(workspace: str, request: Request, path: str = ""):
        with ctx_of(request).unit_of_work() as svc:
            return [dump(s.FileEntryRead, e) for e in svc.files.list(workspace, path)]

    @router.get("/files/{workspace}/content", response_model=s.FileRead, tags=["files"])
    def read_file(workspace: str, request: Request, path: str = Query(min_length=1)):
        with ctx_of(request).unit_of_work() as svc:
            content = svc.files.read(workspace, path)
        return JSONResponse(dump(s.FileRead, content), headers={"ETag": f'"{content.etag}"'})

    @router.put("/files/{workspace}/content", response_model=s.FileRead, tags=["files"])
    def write_file(workspace: str, payload: s.FileWrite, request: Request, path: str = Query(min_length=1),
                   if_match: str | None = Header(None, alias="If-Match"),
                   if_none_match: str | None = Header(None, alias="If-None-Match")):
        with ctx_of(request).unit_of_work() as svc:
            content = svc.files.write(workspace, path, payload.text,
                                      if_match=if_match.strip('"') if if_match else None,
                                      create_only=(if_none_match or "").strip() == "*")
        return JSONResponse(dump(s.FileRead, content), headers={"ETag": f'"{content.etag}"'})

    # ---- hooks and settings ------------------------------------------------

    @router.get("/hooks/deliveries", response_model=list[s.HookDeliveryRead], tags=["hooks"])
    def hook_deliveries(request: Request, hook: str | None = None, limit: int = Query(50, ge=1, le=500)):
        with ctx_of(request).unit_of_work() as svc:
            query = select(HookDeliveryRow).order_by(HookDeliveryRow.id.desc()).limit(limit)
            if hook:
                query = query.where(HookDeliveryRow.hook == hook)
            return [dump(s.HookDeliveryRead, row) for row in svc.store.session.scalars(query)]

    @router.get("/settings", tags=["settings"])
    def read_settings(request: Request) -> dict:
        current = ctx_of(request).settings
        return {name: getattr(current, name) for name in sorted(API_SETTINGS)}

    @router.patch("/settings", tags=["settings"])
    def change_settings(changes: dict, request: Request) -> dict:
        """Change live settings (e.g. tighten the rate limit) without a restart."""
        not_allowed = set(changes) - API_SETTINGS
        if not_allowed:
            raise DataError(f"cannot change {sorted(not_allowed)} through the API; "
                            f"allowed: {sorted(API_SETTINGS)}")
        ctx = ctx_of(request)
        for name, value in changes.items():
            save_config_value(ctx.settings, name, value)
        current = ctx.settings                     # reading it reloads config.json
        return {name: getattr(current, name) for name in sorted(API_SETTINGS)}

    return router
