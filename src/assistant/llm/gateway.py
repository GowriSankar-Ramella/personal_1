"""The gateway: the ONE door every model call goes through.

    result = ctx.gateway.invoke([HumanMessage("hi")], assistant="general")
    result.message, result.model, result.reason, result.cost_usd

    for chunk in ctx.gateway.stream(messages, assistant="calendar"): ...

    model = ctx.gateway.chat_model(assistant="tasks")    # a LangChain chat model,
    graph = build_graph(model.bind_tools(tools))         # so LangGraph can use it

For every request the gateway:
  1. makes the list of models to try, each with the reason it is on the list:
     asked for in this request -> set for this assistant -> the default model
     -> the fallback models (llm_fallback_models), in that order;
  2. skips models that cannot be used (not in the catalog, disabled, provider
     has no key) and says why;
  3. calls the model; on failure it classifies the error (errors.py) and
       - retries the SAME model if the kind is in llm_retry_on (at most
         llm_max_retries times, waiting llm_retry_wait_seconds, doubling),
       - else moves to the NEXT model if the kind is in llm_fallback_on,
       - else stops at once with LLMRequestError;
  4. writes EVERY attempt (also failed ones) to the llm_calls table in its own
     transaction: input, output, tokens, cost, time, which model and why;
  5. if nothing worked: LLMExhaustedError, which lists everything tried.

Keys: providers read them from settings (SecretStr). Recorded text goes
through redact(), so a key echoed in an error message is masked, too.
"""
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from sqlalchemy.orm import Session

from assistant.config import MissingApiKeyError, save_config_value
from assistant.domain import utc_now
from assistant.llm.catalog import TIERS, Catalog
from assistant.llm.errors import (BadOutputError, ConfirmationNeeded, LLMExhaustedError, LLMRequestError,
                                  LLMStreamBroken, ModelUnavailableError, ProviderError, classify)
from assistant.llm.fake import estimate_tokens
from assistant.llm.providers import default_providers
from assistant.models import LlmCallRow
from assistant.observability import current_run_id, obs
from assistant.redaction import redact

log = logging.getLogger("assistant.llm")

MAX_RECORDED_CHARS = 20_000       # per input / output, so one huge request can't bloat the database
MAX_WAIT_SECONDS = 60             # never sleep longer than this between retries
PRICE_WARNING_RATIO = 1.5         # "notably more expensive" = at least 1.5x the price


class _Stopped(Exception):
    """The stop switch (stop_event) was pressed while streaming."""


@dataclass(frozen=True)
class Candidate:
    model: str
    reason: str


@dataclass
class GatewayResult:
    message: AIMessage
    model: str
    reason: str
    cost_usd: float
    request_id: str
    attempts: list[dict] = field(default_factory=list)


def message_text(message: BaseMessage) -> str:
    return message.text if isinstance(message.content, list) else str(message.content)


def _serialize(messages: list[BaseMessage]) -> str:
    items = []
    for m in messages:
        item = {"role": m.type, "content": message_text(m)[:4000]}
        if getattr(m, "tool_calls", None):
            item["tool_calls"] = [{"name": c["name"], "args": c["args"]} for c in m.tool_calls]
        items.append(item)
    return redact(json.dumps(items, ensure_ascii=False, default=str))[:MAX_RECORDED_CHARS]


def _output(message: AIMessage | None) -> str:
    if message is None:
        return ""
    text = message_text(message)
    if message.tool_calls:
        text += "\n[tool calls] " + json.dumps([{"name": c["name"], "args": c["args"]} for c in message.tool_calls],
                                               ensure_ascii=False, default=str)
    return redact(text)[:MAX_RECORDED_CHARS]


def check_output(message: AIMessage | None) -> None:
    """'Odd output' becomes a normal failure, so it is retried / falls back like any other."""
    if message is None:
        raise BadOutputError("the model sent nothing")
    if getattr(message, "invalid_tool_calls", None):
        raise BadOutputError("the model asked for a tool with arguments that are not valid JSON")
    if not message_text(message).strip() and not message.tool_calls:
        raise BadOutputError("the model sent an empty answer")


class Gateway:
    def __init__(self, engine, get_settings: Callable, providers: dict | None = None, feed=None,
                 sleep: Callable[[float], None] = time.sleep, settings_manager=None):
        self.engine = engine
        self.get_settings = get_settings
        self.providers = providers if providers is not None else default_providers()
        self.catalog = Catalog(engine)
        self.feed = feed
        self.sleep = sleep
        self.settings_manager = settings_manager

    @property
    def settings(self):
        return self.get_settings()

    # ---- which models, and can they be used? ------------------------------

    def candidates(self, assistant: str, requested: str | None = None) -> list[Candidate]:
        s = self.settings
        found: list[Candidate] = []
        if requested:
            found.append(Candidate(requested, "asked for in this request"))
        if assistant in s.assistant_models:
            found.append(Candidate(s.assistant_models[assistant], f"set for the {assistant} assistant"))
        found.append(Candidate(s.default_model, "the default model"))
        for n, model in enumerate(s.llm_fallback_models, 1):
            found.append(Candidate(model, f"fallback model #{n}"))
        unique: dict[str, Candidate] = {}
        for c in found:
            unique.setdefault(c.model, c)            # first (most specific) reason wins
        return list(unique.values())

    def unavailable_reason(self, model_id: str) -> str | None:
        info = self.catalog.get(model_id)
        if info is None:
            return f"'{model_id}' is not in the model catalog"
        if not info.enabled:
            return f"'{model_id}' is disabled in the model catalog"
        provider = self.providers.get(info.provider)
        if provider is None:
            return f"provider '{info.provider}' is not available in this app"
        return provider.problem(self.settings)

    def effective_model(self, assistant: str) -> dict:
        """Which model this assistant would use right now, and why (for the UI)."""
        for c in self.candidates(assistant):
            if self.unavailable_reason(c.model) is None:
                return {"model": c.model, "reason": c.reason}
        return {"model": None, "reason": "no usable model (see GET /api/v2/llm/models)"}

    # ---- changing models: checked first -----------------------------------

    def check_change(self, current: str | None, new: str) -> list[str]:
        """Stop (ModelUnavailableError) if `new` can't be used; return warnings if it is
        notably stronger or more expensive than `current`."""
        problem = self.unavailable_reason(new)
        if problem:
            raise ModelUnavailableError(f"cannot switch to '{new}': {problem}")
        old, info = (self.catalog.get(current) if current else None), self.catalog.get(new)
        if old is None or old.id == info.id:
            return []
        warnings = []
        if info.tier > old.tier:
            warnings.append(f"'{new}' is a {TIERS[info.tier]} model, stronger than '{old.id}' "
                            f"({TIERS[old.tier]}); answers may be slower and cost more.")
        for part in ("input", "output"):
            old_price, new_price = getattr(old, f"{part}_per_mtok"), getattr(info, f"{part}_per_mtok")
            if new_price > old_price * PRICE_WARNING_RATIO:
                ratio = new_price / old_price if old_price else float("inf")
                warnings.append(f"{part} tokens cost ${new_price:g} per million on '{new}' vs ${old_price:g} "
                                f"on '{old.id}' ({ratio:.1f}x).")
        return warnings

    def _save(self, key: str, value) -> None:
        save_config_value(self.settings, key, value)
        if self.settings_manager is not None:
            self.settings_manager.reload_if_changed()
        if getattr(self.settings, key) != value:
            raise ModelUnavailableError(
                f"saved to config.json, but DA_{key.upper()} in .env or the environment overrides it; "
                "remove it there to manage models from the app")

    def set_default(self, model: str, confirm: bool = False) -> dict:
        warnings = self.check_change(self.settings.default_model, model)
        if warnings and not confirm:
            raise ConfirmationNeeded(warnings)
        previous = self.settings.default_model
        self._save("default_model", model)
        log.info("Default model changed from %s to %s", previous, model)
        return {"model": model, "previous": previous, "warnings": warnings}

    def set_assistant_model(self, assistant: str, model: str | None, confirm: bool = False) -> dict:
        models = dict(self.settings.assistant_models)
        current = models.get(assistant, self.settings.default_model)
        warnings = []
        if model is None:
            models.pop(assistant, None)
        else:
            warnings = self.check_change(current, model)
            if warnings and not confirm:
                raise ConfirmationNeeded(warnings)
            models[assistant] = model
        self._save("assistant_models", models)
        return {"assistant": assistant, "model": model, "warnings": warnings,
                "effective": self.effective_model(assistant)}

    def set_fallbacks(self, models: list[str], confirm: bool = False) -> dict:
        warnings = []
        for model in models:
            warnings += self.check_change(self.settings.default_model, model)
        if warnings and not confirm:
            raise ConfirmationNeeded(warnings)
        self._save("llm_fallback_models", models)
        return {"fallback_models": models, "warnings": warnings}

    # ---- calling ------------------------------------------------------------

    def invoke(self, messages: list[BaseMessage], **options) -> GatewayResult:
        run = self._execute(messages, streaming=False, **options)
        try:
            while True:
                next(run)
        except StopIteration as done:
            return done.value

    def stream(self, messages: list[BaseMessage], **options) -> Iterator[AIMessageChunk]:
        """Yields chunks. Returns (StopIteration.value) the GatewayResult when complete."""
        return (yield from self._execute(messages, streaming=True, **options))

    def chat_model(self, assistant: str = "general", **options) -> "GatewayChatModel":
        return GatewayChatModel(gateway=self, assistant=assistant, options=options)

    def _execute(self, messages, *, streaming: bool, assistant: str = "general", tools=(),
                 conversation_id: str | None = None, prompt_version: str = "", requested_model: str | None = None,
                 meta: dict | None = None, trace: list | None = None, stop_event=None):
        s = self.settings
        request_id = uuid.uuid4().hex[:16]
        attempts: list[dict] = []
        input_text = _serialize(messages)
        base = {"request_id": request_id, "assistant": assistant, "conversation_id": conversation_id,
                "prompt_version": prompt_version, "input_text": input_text, "meta": meta or {}}
        why_next = ""
        for candidate in self.candidates(assistant, requested_model):
            reason = candidate.reason + why_next
            problem = self.unavailable_reason(candidate.model)
            if problem:
                attempts.append({"model": candidate.model, "status": "skipped", "error_kind": None,
                                 "error": problem, "reason": reason})
                continue
            info = self.catalog.get(candidate.model)
            provider = self.providers[info.provider]
            for attempt_no in range(1, s.llm_max_retries + 2):
                chat = provider.model(info.id, s)
                if tools:
                    chat = chat.bind_tools(list(tools))
                started_at, sent_any, message = time.perf_counter(), False, None
                record = base | {"provider": info.provider, "model": info.id, "reason": reason,
                                 "attempt": len([a for a in attempts if a["status"] != "skipped"]) + 1}
                try:
                    if streaming:
                        for chunk in chat.stream(messages, config={"callbacks": []}):
                            message = chunk if message is None else message + chunk
                            if message_text(chunk):
                                sent_any = True
                            yield chunk
                            if stop_event is not None and stop_event.is_set():
                                raise _Stopped()
                        if message is not None:
                            message = AIMessage(content=message.content, tool_calls=message.tool_calls,
                                                invalid_tool_calls=message.invalid_tool_calls,
                                                usage_metadata=message.usage_metadata,
                                                response_metadata=message.response_metadata)
                    else:
                        message = chat.invoke(messages, config={"callbacks": []})
                    check_output(message)
                except (GeneratorExit, _Stopped) as stopped:
                    # The user pressed stop / left. The HTTP stream is closed; record what was used.
                    # The provider still bills what it processed, so we keep an ESTIMATE (marked as such).
                    text = message_text(message) if message is not None else ""
                    inp, out = estimate_tokens(input_text), (estimate_tokens(text) if text else 0)
                    self._record(record | {"status": "stopped", "duration_ms": _ms(started_at),
                                           "output_text": redact(text)[:MAX_RECORDED_CHARS], "estimated": True,
                                           "input_tokens": inp, "output_tokens": out,
                                           "cost_usd": self.catalog.cost(info, inp, out)}, info)
                    if isinstance(stopped, GeneratorExit):
                        raise
                    return None
                except Exception as exc:
                    error = classify(exc)
                    self._record(record | {"status": "error", "error_kind": error.kind, "error": str(error),
                                           "duration_ms": _ms(started_at), "output_text": _output(message)}, info)
                    attempts.append({"model": info.id, "status": "error", "error_kind": error.kind,
                                     "error": str(error), "reason": reason})
                    if sent_any:   # part of the answer is already on the user's screen: no silent switch
                        raise LLMStreamBroken(f"the answer from {info.id} broke off ({error.kind}); "
                                              "ask again to get a complete answer") from None
                    if error.kind in s.llm_retry_on and attempt_no <= s.llm_max_retries:
                        wait = min(MAX_WAIT_SECONDS, s.llm_retry_wait_seconds * 2 ** (attempt_no - 1))
                        if error.retry_after:
                            wait = min(MAX_WAIT_SECONDS, max(wait, error.retry_after))
                        self.sleep(wait)
                        reason = f"{candidate.reason}{why_next}; retry {attempt_no} after {error.kind}"
                        continue
                    if error.kind in s.llm_fallback_on:
                        why_next = f"; used because {info.id} failed ({error.kind})"
                        break
                    raise LLMRequestError(error, attempts) from None
                else:
                    usage = message.usage_metadata or {}
                    inp, out = usage.get("input_tokens"), usage.get("output_tokens")
                    estimated = inp is None or out is None
                    if estimated:
                        inp, out = estimate_tokens(input_text), estimate_tokens(_output(message))
                    cost = self.catalog.cost(info, inp, out)
                    self._record(record | {"status": "ok", "duration_ms": _ms(started_at), "input_tokens": inp,
                                           "output_tokens": out, "estimated": estimated, "cost_usd": cost,
                                           "output_text": _output(message)}, info)
                    attempts.append({"model": info.id, "status": "ok", "error_kind": None, "error": "",
                                     "reason": reason})
                    result = GatewayResult(message, info.id, reason, cost, request_id, attempts)
                    if trace is not None:
                        trace.append(result)
                    return result
        if attempts and all(a["status"] == "skipped" for a in attempts) and \
                any("API key" in a["error"] for a in attempts):
            raise MissingApiKeyError(
                "No Anthropic API key found, so no model can be called. Add DA_ANTHROPIC_API_KEY=<your key> "
                "to the .env file in the project folder (see .env.example), then start again.")
        raise LLMExhaustedError(attempts)

    # ---- the record -----------------------------------------------------------

    def _record(self, values: dict, info) -> None:
        values = {k: v for k, v in values.items()}
        values["error"] = redact(values.get("error", ""))[:2000]
        row = LlmCallRow(at=utc_now(), run_id=current_run_id(), **values)
        try:
            with Session(self.engine) as session, session.begin():   # its own transaction: kept even
                session.add(row)                                      # if the caller's work rolls back
        except Exception:
            log.exception("Could not record a model call")
        obs.record("llm.call", status=values["status"], duration_ms=values.get("duration_ms"),
                   cost_usd=values.get("cost_usd", 0.0),
                   details={"model": values["model"], "assistant": values["assistant"],
                            "attempt": values["attempt"], "error_kind": values.get("error_kind"),
                            "input_tokens": values.get("input_tokens", 0),
                            "output_tokens": values.get("output_tokens", 0), "reason": values["reason"]})
        if self.feed is not None:
            self.feed.publish("llm", {"model": values["model"], "assistant": values["assistant"],
                                      "status": values["status"], "error_kind": values.get("error_kind"),
                                      "cost_usd": values.get("cost_usd", 0.0), "reason": values["reason"]})


def _ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 2)


class GatewayChatModel(BaseChatModel):
    """A LangChain chat model whose every call goes through the gateway.

    LangGraph (and anything else in LangChain) can use it like any chat model;
    it never talks to a provider directly. `trace` (a list) collects each
    successful GatewayResult, so the caller learns which model answered and why.
    """
    gateway: Any
    assistant: str = "general"
    options: dict = {}
    tools: list = []

    @property
    def _llm_type(self) -> str:
        return "gateway"

    def bind_tools(self, tools, **kwargs):
        return self.model_copy(update={"tools": list(tools)})

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        result = self.gateway.invoke(messages, assistant=self.assistant, tools=self.tools, **self.options)
        message = result.message.model_copy(update={"response_metadata": {
            **result.message.response_metadata, "gateway": {"model": result.model, "reason": result.reason,
                                                            "cost_usd": result.cost_usd}}})
        return ChatResult(generations=[ChatGeneration(message=message)])

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        for chunk in self.gateway.stream(messages, assistant=self.assistant, tools=self.tools, **self.options):
            piece = ChatGenerationChunk(message=chunk)
            if run_manager and message_text(chunk):
                run_manager.on_llm_new_token(message_text(chunk), chunk=piece)
            yield piece


__all__ = ["Gateway", "GatewayChatModel", "GatewayResult", "Candidate", "check_output", "message_text",
           "ProviderError"]
