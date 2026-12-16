"""M6 endpoints (v2): the user's documents.

  GET    /api/v2/knowledge/status                 the state of the index (stretch goal)
  GET    /api/v2/knowledge/sources                indexed folders
  POST   /api/v2/knowledge/sources                {workspace, path, exclude} -> 202 + the index job
  PATCH  /api/v2/knowledge/sources/{id}           {exclude}: change what is left out (re-index follows)
  DELETE /api/v2/knowledge/sources/{id}           forget the folder's documents (files are untouched)
  POST   /api/v2/knowledge/sources/{id}/index     -> 202: look for changes now
  GET    /api/v2/knowledge/documents              ?status=indexed|needs_ocr|failed|skipped|changing
  POST   /api/v2/knowledge/search                 {query, assistant?, top_k?}: passages + why each ranked there
  POST   /api/v2/knowledge/check                  look for damage (changes nothing)
  POST   /api/v2/knowledge/repair                 fix it from the database
  POST   /api/v2/knowledge/rebuild                {from_files} -> 202: re-make vectors, or re-read every file
  GET    /api/v2/knowledge/conflicts              ?status=open|dismissed
  POST   /api/v2/knowledge/conflicts/{id}/dismiss
  POST   /api/v2/knowledge/conflicts/scan         {limit} -> 202: ask the model about similar passages
  POST   /api/v2/knowledge/eval                   {questions?}: retrieval quality, compared with last time
  GET    /api/v2/knowledge/eval/history
  GET    /api/v2/knowledge/tables                 ?assistant=
  GET    /api/v2/knowledge/tables/{id}
  POST   /api/v2/knowledge/tables/{id}/query      {sql}: read-only SELECT
"""
import json

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from assistant.api.routes import ctx_of, require_token
from assistant.config import ASSISTANTS
from assistant.knowledge import tables
from assistant.knowledge.retrieval import Retriever, eval_history, record_eval, run_eval
from assistant.repository import DataError, NotFoundError


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceIn(_In):
    workspace: str
    path: str = ""
    exclude: list[str] = []


class ExcludeIn(_In):
    exclude: list[str]


class SearchIn(_In):
    query: str = Field(min_length=1, max_length=2000)
    assistant: str | None = None
    top_k: int | None = Field(default=None, ge=1, le=50)
    explain: bool = True


class RebuildIn(_In):
    from_files: bool = False


class ScanIn(_In):
    limit: int = Field(default=10, ge=1, le=200)


class EvalQuestion(_In):
    id: str | None = None
    question: str
    relevant: list[str] = []
    answerable: bool = True


class EvalIn(_In):
    questions: list[EvalQuestion] | None = None
    k: int | None = Field(default=None, ge=1, le=50)


class QueryIn(_In):
    sql: str = Field(min_length=1, max_length=4000)


def document_out(d) -> dict:
    return {"id": d.id, "source_id": d.source_id, "workspace": d.workspace, "path": d.path, "kind": d.kind,
            "title": d.title, "status": d.status, "detail": d.detail, "passages": d.chunks, "size": d.size,
            "version_group": d.version_group, "indexed_at": d.indexed_at}


def default_questions(settings) -> list[dict]:
    path = settings.knowledge_dir / "questions.json"
    if not path.exists():
        raise DataError(f"no question set: send 'questions', or put a list of "
                        f"{{question, relevant, answerable}} in {path.name} in the knowledge folder")
    return json.loads(path.read_text(encoding="utf-8"))


def enqueue_index(ctx, source_id: str, reason: str) -> int:
    with Session(ctx.engine) as session, session.begin():
        return ctx.queue.enqueue(session, "knowledge.index", {"source_id": source_id},
                                 dedupe_key=f"knowledge.index:{source_id}", reason=reason).id


def build_knowledge_router() -> APIRouter:
    router = APIRouter(prefix="/api/v2/knowledge", dependencies=[Depends(require_token)], tags=["knowledge"])

    @router.get("/status")
    def status(request: Request) -> dict:
        return ctx_of(request).knowledge.status()

    @router.get("/sources")
    def sources(request: Request) -> list[dict]:
        return ctx_of(request).knowledge.sources()

    @router.post("/sources", status_code=202)
    def add_source(payload: SourceIn, request: Request) -> dict:
        ctx = ctx_of(request)
        source = ctx.knowledge.add_source(payload.workspace, payload.path, payload.exclude)
        job_id = enqueue_index(ctx, source["id"], "folder added")
        return {"source": source, "job": ctx.queue.get(job_id)}

    @router.patch("/sources/{source_id}")
    def change_source(source_id: str, payload: ExcludeIn, request: Request) -> dict:
        ctx = ctx_of(request)
        source = ctx.knowledge.set_exclude(source_id, payload.exclude)
        return {"source": source, "job": ctx.queue.get(enqueue_index(ctx, source_id, "exclusions changed"))}

    @router.delete("/sources/{source_id}", status_code=204)
    def remove_source(source_id: str, request: Request) -> Response:
        ctx = ctx_of(request)
        ctx.knowledge.source(source_id)                      # 404 if unknown
        ctx.knowledge.remove_source(source_id)
        return Response(status_code=204)

    @router.post("/sources/{source_id}/index", status_code=202)
    def index_now(source_id: str, request: Request) -> dict:
        ctx = ctx_of(request)
        ctx.knowledge.source(source_id)
        return ctx.queue.get(enqueue_index(ctx, source_id, "asked for"))

    @router.get("/documents")
    def documents(request: Request, status: str | None = None, source_id: str | None = None) -> list[dict]:
        return [document_out(d) for d in ctx_of(request).knowledge.documents(source_id, status)]

    @router.post("/search")
    def search(payload: SearchIn, request: Request) -> dict:
        ctx = ctx_of(request)
        if payload.assistant and payload.assistant not in ASSISTANTS:
            raise NotFoundError(f"no assistant '{payload.assistant}'")
        result = Retriever(ctx.knowledge, ctx.queue).search(payload.query, payload.assistant, payload.top_k)
        return result.to_dict(payload.explain)

    @router.post("/check")
    def check(request: Request) -> dict:
        return ctx_of(request).knowledge.check()

    @router.post("/repair")
    def repair(request: Request) -> dict:
        return ctx_of(request).knowledge.repair()

    @router.post("/rebuild", status_code=202)
    def rebuild(payload: RebuildIn, request: Request) -> dict:
        ctx = ctx_of(request)
        with Session(ctx.engine) as session, session.begin():
            job_id = ctx.queue.enqueue(session, "knowledge.rebuild", payload.model_dump(),
                                       dedupe_key="knowledge.rebuild").id
        return ctx.queue.get(job_id)

    @router.get("/conflicts")
    def conflicts(request: Request, status: str | None = "open") -> list[dict]:
        return ctx_of(request).knowledge.conflicts(status or None)

    @router.post("/conflicts/{conflict_id}/dismiss")
    def dismiss(conflict_id: int, request: Request) -> dict:
        ctx_of(request).knowledge.set_conflict_status(conflict_id, "dismissed")
        return {"id": conflict_id, "status": "dismissed"}

    @router.post("/conflicts/scan", status_code=202)
    def scan(payload: ScanIn, request: Request) -> dict:
        ctx = ctx_of(request)
        with Session(ctx.engine) as session, session.begin():
            job_id = ctx.queue.enqueue(session, "knowledge.conflicts", payload.model_dump(),
                                       dedupe_key="knowledge.conflicts").id
        return ctx.queue.get(job_id)

    @router.post("/eval")
    def evaluate(payload: EvalIn, request: Request) -> dict:
        ctx = ctx_of(request)
        questions = ([q.model_dump() for q in payload.questions] if payload.questions
                     else default_questions(ctx.settings))
        result = run_eval(ctx.knowledge, questions, payload.k)
        return record_eval(ctx.settings.data_dir / "retrieval_evals.jsonl", result, questions)

    @router.get("/eval/history")
    def history(request: Request) -> list[dict]:
        return eval_history(ctx_of(request).settings.data_dir / "retrieval_evals.jsonl")

    @router.get("/tables")
    def list_tables(request: Request, assistant: str | None = None) -> list[dict]:
        return tables.list_tables(ctx_of(request).knowledge, assistant)

    @router.get("/tables/{table_id}")
    def describe_table(table_id: str, request: Request) -> dict:
        return tables.describe(ctx_of(request).knowledge, table_id)

    @router.post("/tables/{table_id}/query")
    def query_table(table_id: str, payload: QueryIn, request: Request) -> dict:
        return tables.query(ctx_of(request).knowledge, table_id, payload.sql)

    return router
