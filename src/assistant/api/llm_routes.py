"""M5 endpoints (v2): models, usage and cost, the assistants and their conversations.

  GET    /api/v2/llm/providers             providers, whether each is usable, their models
  GET    /api/v2/llm/models                the catalog with prices, and whether each model is usable
  POST   /api/v2/llm/models                add a model
  PATCH  /api/v2/llm/models/{id}           change price / tier / enabled ...
  GET    /api/v2/llm/default               default model, fallbacks, per-assistant models
  PUT    /api/v2/llm/default               {model, confirm}: CHECKED (422 / 409 confirmation_needed)
  PUT    /api/v2/llm/fallbacks             {models, confirm}: checked the same way
  GET    /api/v2/llm/usage                 total cost, and by model / assistant / day / prompt version
  GET    /api/v2/llm/calls                 every attempt: which model, why, tokens, cost, errors

  GET    /api/v2/assistants                the assistants, the model each would use and why
  PUT    /api/v2/assistants/{name}/model   {model|null, confirm}: checked
  POST   /api/v2/assistants/{name}/chat         one answer (JSON)
  POST   /api/v2/assistants/{name}/chat/stream  the answer as it is written (SSE)

  GET    /api/v2/conversations             saved conversations (works offline)
  GET    /api/v2/conversations/{id}
  GET    /api/v2/conversations/{id}/messages

No endpoint ever returns a key: providers say only whether they are configured.
"""
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request

from assistant.agents import prompts
from assistant.api import schemas as s
from assistant.api.background import page, streams
from assistant.api.routes import ctx_of, dump, require_token
from assistant.api.streaming import stream_text
from assistant.config import ASSISTANTS
from assistant.llm.catalog import ModelInfo
from assistant.llm.usage import list_calls, usage_report
from assistant.repository import NotFoundError


def _assistant(name: str) -> str:
    if name not in ASSISTANTS:
        raise NotFoundError(f"no assistant '{name}'; choose from {', '.join(sorted(ASSISTANTS))}")
    return name


def build_llm_router() -> APIRouter:
    router = APIRouter(prefix="/api/v2", dependencies=[Depends(require_token)])

    # ---- providers and the catalog ---------------------------------------------

    @router.get("/llm/providers", tags=["models"])
    def providers(request: Request) -> list[dict]:
        gateway = ctx_of(request).gateway
        models = gateway.catalog.list()
        out = []
        for name, provider in gateway.providers.items():
            problem = provider.problem(gateway.settings)
            out.append({"name": name, "configured": problem is None, "problem": problem,
                        "models": [m.id for m in models if m.provider == name]})
        return out

    def model_out(gateway, info: ModelInfo) -> dict:
        problem = gateway.unavailable_reason(info.id)
        return info.as_dict() | {"usable": problem is None, "problem": problem}

    @router.get("/llm/models", tags=["models"])
    def list_models(request: Request) -> list[dict]:
        gateway = ctx_of(request).gateway
        return [model_out(gateway, m) for m in gateway.catalog.list()]

    @router.post("/llm/models", status_code=201, tags=["models"])
    def add_model(payload: s.ModelCreate, request: Request) -> dict:
        gateway = ctx_of(request).gateway
        return model_out(gateway, gateway.catalog.add(ModelInfo(**payload.model_dump())))

    @router.patch("/llm/models/{model_id:path}", tags=["models"])
    def change_model(model_id: str, payload: s.ModelUpdate, request: Request) -> dict:
        gateway = ctx_of(request).gateway
        info = gateway.catalog.update(model_id, payload.model_dump(exclude_none=True))
        settings, warnings = gateway.settings, []
        in_use = {settings.default_model, *settings.llm_fallback_models, *settings.assistant_models.values()}
        if not info.enabled and info.id in in_use:
            warnings.append(f"'{info.id}' is still chosen in your model settings; requests will skip it "
                            "and use the next model on the list.")
        return model_out(gateway, info) | {"warnings": warnings}

    # ---- choosing models (checked) ----------------------------------------------

    def choices(gateway) -> dict:
        settings = gateway.settings
        return {"default_model": settings.default_model, "fallback_models": settings.llm_fallback_models,
                "assistant_models": settings.assistant_models,
                "default_problem": gateway.unavailable_reason(settings.default_model)}

    @router.get("/llm/default", tags=["models"])
    def get_default(request: Request) -> dict:
        return choices(ctx_of(request).gateway)

    @router.put("/llm/default", tags=["models"])
    def set_default(payload: s.ModelChoice, request: Request) -> dict:
        """Refused (422 model_unavailable) if the model can't be used; 409 confirmation_needed,
        with the warnings, if it is notably stronger or more expensive. Resend with confirm=true."""
        if not payload.model:
            raise ValueError("give the model id")
        gateway = ctx_of(request).gateway
        return gateway.set_default(payload.model, payload.confirm) | choices(gateway)

    @router.put("/llm/fallbacks", tags=["models"])
    def set_fallbacks(payload: s.FallbackChoice, request: Request) -> dict:
        gateway = ctx_of(request).gateway
        return gateway.set_fallbacks(payload.models, payload.confirm) | choices(gateway)

    # ---- usage and cost -----------------------------------------------------------

    @router.get("/llm/usage", tags=["models"])
    def usage(request: Request, since: datetime | None = None, until: datetime | None = None,
              assistant: str | None = None) -> dict:
        """Total cost, and where it went. `since`/`until`: e.g. 2026-12-01T00:00:00Z."""
        return usage_report(ctx_of(request).engine, since, until, assistant)

    @router.get("/llm/calls", tags=["models"])
    def calls(request: Request, conversation_id: str | None = None, request_id: str | None = None,
              full: bool = Query(False, description="include the (redacted) text sent and received"),
              limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)) -> dict:
        items = list_calls(ctx_of(request).engine, conversation_id, request_id, limit, offset, full)
        return page(items, limit, offset)

    # ---- the assistants --------------------------------------------------------------

    @router.get("/assistants", tags=["assistants"])
    def assistants(request: Request) -> list[dict]:
        ctx = ctx_of(request)
        styles = ctx.settings.assistant_styles
        return [{"name": name, "description": prompts.describe(name),
                 "model": ctx.gateway.effective_model(name), "prompt_version": prompts.prompt_version(name),
                 "style": styles.get(name) or styles.get("*", "")} for name in sorted(ASSISTANTS)]

    @router.put("/assistants/{name}/model", tags=["assistants"])
    def assistant_model(name: str, payload: s.ModelChoice, request: Request) -> dict:
        """model=null: this assistant uses the default model again."""
        return ctx_of(request).gateway.set_assistant_model(_assistant(name), payload.model, payload.confirm)

    @router.post("/assistants/{name}/chat", tags=["assistants"])
    def chat(name: str, payload: s.ChatRequest, request: Request) -> dict:
        """Ask an assistant. Without conversation_id a new conversation starts."""
        return ctx_of(request).chat.send(_assistant(name), payload.message, payload.conversation_id, payload.model)

    @router.post("/assistants/{name}/chat/stream", tags=["assistants"])
    def chat_stream(name: str, payload: s.ChatRequest, request: Request):
        """Server-Sent Events: start, conversation, chunk..., done, end (or error).
        Stop with POST /api/v2/streams/{stream_id}/stop or by closing the connection;
        what was shown is saved, marked "stopped"."""
        pieces = ctx_of(request).chat.stream(_assistant(name), payload.message, payload.conversation_id,
                                             payload.model)
        return stream_text(request, streams, f"chat.{name}", pieces, pace=0)

    # ---- conversations (read from the database only: available offline) ---------------

    @router.get("/conversations", tags=["assistants"])
    def conversations(request: Request, limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)):
        items = ctx_of(request).chat.conversations(limit, offset)
        return page([dump(s.ConversationRead, c) for c in items], limit, offset)

    @router.get("/conversations/{conversation_id}", tags=["assistants"])
    def conversation(conversation_id: str, request: Request) -> dict:
        return dump(s.ConversationRead, ctx_of(request).chat.conversation(conversation_id))

    @router.get("/conversations/{conversation_id}/messages", tags=["assistants"])
    def messages(conversation_id: str, request: Request) -> list[dict]:
        return [dump(s.MessageRead, m) for m in ctx_of(request).chat.messages(conversation_id)]

    return router
