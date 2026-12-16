"""Talking to an assistant: conversations that are saved, continued and shortened.

    reply = ctx.chat.send("tasks", "mark the report as done")
    reply = ctx.chat.send("tasks", "the weekly one", conversation_id=reply["conversation_id"])

    for piece in ctx.chat.stream("calendar", "what's on tomorrow?"): ...   # text as it arrives

One turn:
  1. the user's message is SAVED FIRST (so it is there even if every model fails,
     and readable offline);
  2. the context is built: system prompt (+ remembered facts + style + summary
     of older messages) + the most recent llm_context_messages messages;
  3. a LangGraph loop runs: model -> tools -> model ... (at most llm_max_steps
     rounds). The model is the gateway's chat model, so retries, fallbacks and
     the cost record all apply;
  4. the answer is saved with meta: which model answered and why, cost,
     what was changed, the prompt version, what the context contained;
  5. if older messages no longer fit, a background job (conversation.summarize)
     folds them into the conversation's summary.

M6, answers from documents: the tools label every passage they show [S1], [S2] ...
After the answer, its citations are checked against those labels (made-up labels are
reported in meta "invalid_citations"), and a "Sources:" list of the passages it
actually cited is added by the code, not by the model, so it is always accurate.
"""
import logging
import re
import threading
from datetime import timedelta

from sqlalchemy import func, select
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from assistant.agents import prompts
from assistant.agents.tools import ToolBox
from assistant.config import ASSISTANTS
from assistant.domain import Conversation, Message, utc_now
from assistant.jobs import JobKind, register
from assistant.llm.gateway import message_text
from assistant.models import MessageRow
from assistant.repository import DataError, NotFoundError

log = logging.getLogger("assistant.chat")
_CITATION = re.compile(r"\[S(\d+)\]")


def build_graph(model, tools: list):
    """The agent loop: the model answers, or asks for tools; tool results go back to the model."""
    bound = model.bind_tools(tools) if tools else model

    def call_model(state: MessagesState) -> dict:
        return {"messages": [bound.invoke(state["messages"])]}

    graph = StateGraph(MessagesState)
    graph.add_node("model", call_model)
    graph.add_edge(START, "model")
    if tools:
        graph.add_node("tools", ToolNode(tools))
        graph.add_conditional_edges("model", tools_condition)      # tool calls? -> "tools", else END
        graph.add_edge("tools", "model")
    else:
        graph.add_edge("model", END)
    return graph.compile()


class Turn:
    """Everything prepared for one answer."""

    def __init__(self, conversation: Conversation, messages: list, graph, toolbox: ToolBox, trace: list,
                 context: dict, prompt_version: str, assistant: str, steps: int):
        self.conversation = conversation
        self.messages = messages
        self.graph = graph
        self.toolbox = toolbox
        self.trace = trace
        self.context = context
        self.prompt_version = prompt_version
        self.assistant = assistant
        self.config = {"recursion_limit": 2 * steps + 1}
        self.steps = steps


class ChatService:
    def __init__(self, ctx):
        self.ctx = ctx

    @staticmethod
    def _add_message(svc, conversation_id: str, role: str, content: str, meta: dict) -> Message:
        """Messages are ordered by time. The Windows clock can give two quick messages the
        same time, so each new one is made at least 1 microsecond later than the last."""
        last = svc.store.session.scalar(select(func.max(MessageRow.created_at))
                                        .where(MessageRow.conversation_id == conversation_id))
        now = utc_now()
        if last is not None and now <= last:
            now = last + timedelta(microseconds=1)
        message = Message(conversation_id=conversation_id, role=role, content=content, meta=meta,
                          created_at=now, updated_at=now)
        return svc.store.messages.add(message)

    # ---- conversations (no model needed: this works offline) ----------------

    def conversations(self, limit: int = 50, offset: int = 0) -> list[Conversation]:
        with self.ctx.unit_of_work() as svc:
            return svc.store.conversations.list(limit=limit, offset=offset)

    def conversation(self, conversation_id: str) -> Conversation:
        with self.ctx.unit_of_work() as svc:
            return svc.store.conversations.get(conversation_id)

    def messages(self, conversation_id: str) -> list[Message]:
        with self.ctx.unit_of_work() as svc:
            svc.store.conversations.get(conversation_id)        # 404 if unknown
            found = svc.store.messages.list(conversation_id=conversation_id, limit=None)
        return sorted(found, key=lambda m: (m.created_at, m.id))

    # ---- one turn ----------------------------------------------------------------

    def _start(self, assistant: str, text: str, conversation_id: str | None) -> tuple[Conversation, Message]:
        if assistant not in ASSISTANTS:
            raise NotFoundError(f"no assistant '{assistant}'; choose from {', '.join(sorted(ASSISTANTS))}")
        if not text.strip():
            raise DataError("the message is empty")
        with self.ctx.unit_of_work() as svc:
            if conversation_id:
                conversation = svc.store.conversations.get(conversation_id)
            else:
                title = " ".join(text.split())[:60] or "Conversation"
                conversation = svc.store.conversations.add(Conversation(title=title, assistant=assistant))
            message = self._add_message(svc, conversation.id, "user", text, {"assistant": assistant})
        return conversation, message

    def _prepare(self, assistant: str, conversation: Conversation, model: str | None,
                 stop_event: threading.Event | None = None) -> Turn:
        s = self.ctx.settings
        history = self.messages(conversation.id)
        if conversation.summary_upto is not None:
            history = [m for m in history if m.created_at > conversation.summary_upto]
        recent = history[-s.llm_context_messages:]
        toolbox = ToolBox(self.ctx, assistant, conversation.id)
        tools = toolbox.for_assistant()
        memories = toolbox.memories()
        style = s.assistant_styles.get(assistant) or s.assistant_styles.get("*", "")
        system = prompts.system_prompt(assistant, s.timezone, memories, style, conversation.summary)
        messages = [SystemMessage(system)] + [
            HumanMessage(m.content) if m.role == "user" else AIMessage(m.content) for m in recent]
        context = {"history_messages": len(recent), "older_not_sent": len(history) - len(recent),
                   "summary_used": bool(conversation.summary), "memories": len(memories), "tools": len(tools),
                   "system_chars": len(system)}
        version = prompts.prompt_version(assistant)
        trace: list = []
        chat_model = self.ctx.gateway.chat_model(assistant=assistant, conversation_id=conversation.id,
                                                 prompt_version=version, requested_model=model,
                                                 meta={"context": context}, trace=trace,
                                                 stop_event=stop_event)
        return Turn(conversation, messages, build_graph(chat_model, tools), toolbox, trace, context, version,
                    assistant, s.llm_max_steps)

    @staticmethod
    def ground(toolbox: ToolBox, text: str) -> tuple[str, dict]:
        """Check the answer's [S#] citations against the passages the tools really showed,
        and add the Sources footer. Returns (text with footer, meta to add)."""
        if not toolbox.sources and not toolbox.searches:
            return text, {}
        shown = {src["label"]: src for src in toolbox.sources}
        used = list(dict.fromkeys(f"S{n}" for n in _CITATION.findall(text)))
        cited = [shown[label] for label in used if label in shown]
        public = [{k: src.get(k) for k in ("label", "kind", "workspace", "path", "location", "stale")
                   if src.get(k) is not None} for src in cited]
        meta = {"sources": public, "grounded": bool(cited),
                "invalid_citations": [label for label in used if label not in shown],
                "not_in_documents": bool(toolbox.searches) and not any(x["answerable"] for x in toolbox.searches)}
        if cited:
            text = text.rstrip() + "\n\nSources:\n" + "\n".join(
                f"[{src['label']}] {src['path']}" + (f", {src['location']}" if src.get("location") else "")
                + (" (the file changed since it was indexed)" if src.get("stale") else "") for src in cited)
        return text, meta

    def _finish(self, turn: Turn, text: str, stopped: bool = False, note: str = "") -> dict:
        models = list(dict.fromkeys(r.model for r in turn.trace))
        text, grounding = self.ground(turn.toolbox, text)
        meta = {"assistant": turn.assistant, "model": models[-1] if models else None, "models": models,
                "reason": turn.trace[-1].reason if turn.trace else "",
                "cost_usd": round(sum(r.cost_usd for r in turn.trace), 8),
                "actions": turn.toolbox.actions, "prompt_version": turn.prompt_version, "context": turn.context,
                **grounding}
        if stopped:
            meta["stopped"] = True
        if note:
            meta["note"] = note
        with self.ctx.unit_of_work() as svc:
            saved = self._add_message(svc, turn.conversation.id, "assistant", text or "(no answer)", meta)
            if turn.context["older_not_sent"] > 0:
                self.ctx.queue.enqueue(svc.store.session, "conversation.summarize",
                                       {"conversation_id": turn.conversation.id},
                                       dedupe_key=f"summarize:{turn.conversation.id}",
                                       reason="older messages no longer fit in the context")
            self.ctx.memory.schedule_learning(svc.store.session, turn.conversation.id)
        return {"conversation_id": turn.conversation.id, "message_id": saved.id, "reply": saved.content} | meta

    @staticmethod
    def _answer_text(messages: list, start: int) -> str:
        """All text the assistant wrote this turn (it may talk between tool calls)."""
        parts = [message_text(m) for m in messages[start:] if isinstance(m, AIMessage) and message_text(m).strip()]
        return "\n\n".join(parts)

    def send(self, assistant: str, text: str, conversation_id: str | None = None, model: str | None = None) -> dict:
        conversation, _ = self._start(assistant, text, conversation_id)
        turn = self._prepare(assistant, conversation, model)
        try:
            state = turn.graph.invoke({"messages": turn.messages}, config=turn.config)
        except GraphRecursionError:
            return self._finish(turn, f"I stopped after {turn.steps} steps without finishing. "
                                      "Could you make the request more specific?", note="step limit reached")
        return self._finish(turn, self._answer_text(state["messages"], len(turn.messages)))

    def stream(self, assistant: str, text: str, conversation_id: str | None = None, model: str | None = None):
        """Yields ("conversation", {...}) first, then text pieces, then ("done", {...}).

        If the reader stops early (stop button, closed tab), what was shown so far
        is saved, marked "stopped", so the conversation can be continued later.
        """
        conversation, _ = self._start(assistant, text, conversation_id)
        stop = threading.Event()        # pressed when the reader stops: ends the model's HTTP stream
        turn = self._prepare(assistant, conversation, model, stop)
        yield ("conversation", {"conversation_id": conversation.id, "assistant": assistant})
        shown: list[str] = []
        finished = False
        events = turn.graph.stream({"messages": turn.messages}, config=turn.config, stream_mode="messages")
        try:
            for chunk, info in events:
                if isinstance(chunk, AIMessageChunk) and info.get("langgraph_node") == "model":
                    piece = message_text(chunk)
                    if piece:
                        shown.append(piece)
                        yield piece
            finished = True
            answer = "".join(shown).strip()
            result = self._finish(turn, answer)
            if result["reply"].startswith(answer) and len(result["reply"]) > len(answer):
                yield result["reply"][len(answer):]           # the Sources footer
            yield ("done", {k: result[k] for k in ("message_id", "model", "reason", "cost_usd", "actions")}
                   | {k: result[k] for k in ("sources", "grounded") if k in result})
        except GraphRecursionError:
            finished = True
            result = self._finish(turn, "".join(shown).strip(), note="step limit reached")
            yield ("done", {k: result[k] for k in ("message_id", "model", "reason", "cost_usd", "actions")})
        finally:
            stop.set()                      # the model call (in LangGraph's thread) stops at its next piece
            events.close()
            if not finished and shown:
                self._finish(turn, "".join(shown).strip(), stopped=True)


# ---- the background job that shortens long conversations --------------------

def run_summarize(job) -> dict:
    ctx, settings = job.app, job.app.settings
    conversation_id = job.payload["conversation_id"]
    chat = ctx.chat
    try:
        conversation = chat.conversation(conversation_id)
    except NotFoundError:
        return {"skipped": "conversation was deleted"}
    history = chat.messages(conversation_id)
    if conversation.summary_upto is not None:
        history = [m for m in history if m.created_at > conversation.summary_upto]
    older = history[:-settings.llm_context_messages]
    if not older:
        return {"skipped": "nothing to summarise"}
    transcript = "\n".join(f"{m.role}: {m.content[:2000]}" for m in older)
    request = (f"Summary so far:\n{conversation.summary or '(none)'}\n\nNew messages:\n{transcript}")
    result = ctx.gateway.invoke([SystemMessage(prompts.SUMMARIZER), HumanMessage(request)],
                                assistant="summarizer", conversation_id=conversation_id,
                                prompt_version=prompts.prompt_version_of(prompts.SUMMARIZER))
    with ctx.unit_of_work() as svc:
        current = svc.store.conversations.get(conversation_id)
        svc.store.conversations.update(conversation_id, {"summary": message_text(result.message).strip(),
                                                         "summary_upto": older[-1].created_at},
                                       current.version, actor="summarizer")
    return {"summarised_messages": len(older), "model": result.model, "cost_usd": result.cost_usd}


register(JobKind("conversation.summarize", run_summarize, priority=3, max_running=1))
