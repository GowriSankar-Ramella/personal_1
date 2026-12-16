"""A pretend provider for tests and the demo: no network, no key, no cost surprises.

You script what each model does, call by call:

    fake = FakeProvider()
    fake.script("fake-large", ProviderError("rate_limited", "429"),   # 1st call fails
                              "Hello!")                               # 2nd call answers
    fake.script("fake-small", lambda messages: f"I saw {len(messages)} messages")

A step can be:
    "text"                      an answer
    AIMessage(...)              an answer, e.g. with tool_calls=[...]
    an exception                the call fails with it
    MidStream("partial", exc)   (streaming) sends "partial" then fails with exc
    a function(messages)        returns any of the above, decided at call time
When a model's script runs out it answers "(<model id>) ok", or asks
`fake.default(messages)` if that is set (M7: parallel steps call in any order).

Every call is kept in `fake.calls` as (model_id, messages), so tests can see
exactly what context the model was given.
"""
import json
import time
import uuid
from dataclasses import dataclass
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult


@dataclass
class MidStream:
    text: str
    error: Exception


def estimate_tokens(text: str) -> int:
    """A rough count (about 4 characters per token), used when no real count exists."""
    return max(1, len(text) // 4)


def _text_of(messages: list[BaseMessage]) -> str:
    return "\n".join(m.text if isinstance(m.content, list) else str(m.content) for m in messages)


class FakeChatModel(BaseChatModel):
    provider: Any
    model_id: str

    @property
    def _llm_type(self) -> str:
        return "fake"

    def bind_tools(self, tools, **kwargs):
        self.provider.tools_seen.append([getattr(t, "name", str(t)) for t in tools])
        return self                       # the script decides whether tools are "called"

    def _next(self, messages):
        self.provider.calls.append((self.model_id, list(messages)))
        steps = self.provider.scripts.get(self.model_id, [])
        if steps:
            step = steps.pop(0)
        elif self.provider.default is not None:
            step = self.provider.default
        else:
            step = f"({self.model_id}) ok"
        if callable(step) and not isinstance(step, BaseMessage):
            step = step(messages)
        return step

    def _finish(self, step, messages) -> AIMessage:
        if isinstance(step, BaseException):
            raise step
        message = AIMessage(content=step) if isinstance(step, str) else step
        if message.usage_metadata is None:
            inp, out = estimate_tokens(_text_of(messages)), estimate_tokens(str(message.content) or "x")
            message = message.model_copy(update={"usage_metadata": {
                "input_tokens": inp, "output_tokens": out, "total_tokens": inp + out}})
        return message

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        step = self._next(messages)
        if isinstance(step, MidStream):
            raise step.error
        return ChatResult(generations=[ChatGeneration(message=self._finish(step, messages))])

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        step = self._next(messages)
        broken = step if isinstance(step, MidStream) else None
        if broken:
            step = broken.text
        message = self._finish(step, messages)
        words = [w + " " for w in str(message.content).split(" ")] if message.content else []
        if words:
            words[-1] = words[-1][:-1]
        for word in words:
            time.sleep(self.provider.chunk_delay)
            chunk = AIMessageChunk(content=word)
            if run_manager:
                run_manager.on_llm_new_token(word, chunk=ChatGenerationChunk(message=chunk))
            yield ChatGenerationChunk(message=chunk)
        if broken:
            raise broken.error
        tool_chunks = [{"name": c["name"], "args": json.dumps(c["args"]), "id": c.get("id") or uuid.uuid4().hex,
                        "index": i} for i, c in enumerate(message.tool_calls)]
        yield ChatGenerationChunk(message=AIMessageChunk(content="", tool_call_chunks=tool_chunks,
                                                         usage_metadata=message.usage_metadata))


class FakeProvider:
    def __init__(self, name: str = "fake", chunk_delay: float = 0.0):
        self.name = name
        self.scripts: dict[str, list] = {}
        self.calls: list[tuple[str, list]] = []
        self.tools_seen: list[list[str]] = []
        self.chunk_delay = chunk_delay
        self.broken: str | None = None        # set to make problem() report a reason
        self.default = None                   # function(messages) used when a script runs out (M7)

    def script(self, model_id: str, *steps) -> "FakeProvider":
        self.scripts.setdefault(model_id, []).extend(steps)
        return self

    def problem(self, settings) -> str | None:
        return self.broken

    def model(self, model_id: str, settings) -> FakeChatModel:
        return FakeChatModel(provider=self, model_id=model_id)


def tool_call(name: str, **args) -> AIMessage:
    """A scripted answer in which the model asks to use a tool."""
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": uuid.uuid4().hex}])
