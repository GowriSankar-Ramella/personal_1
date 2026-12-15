"""The assistants (M5): tools change data through the services, ambiguous requests
are not guessed, memories are shared, conversations survive restarts and are
shortened when long. Models are scripted fakes."""
from datetime import datetime
from zoneinfo import ZoneInfo

from langchain_core.messages import SystemMessage, ToolMessage
from sqlalchemy import select
from sqlalchemy.orm import Session

from assistant import config
from assistant.agents.prompts import prompt_version
from assistant.domain import Task, TaskStatus
from assistant.llm.errors import LLMExhaustedError, ProviderError
from assistant.llm.fake import tool_call
from assistant.models import LlmCallRow
from assistant.services import AppContext

IST = ZoneInfo("Asia/Kolkata")


def add_tasks(ctx, *titles) -> list[Task]:
    with ctx.unit_of_work() as svc:
        return [svc.tasks.create(t) for t in titles]


def system_text(fake, call: int = -1) -> str:
    messages = fake.calls[call][1]
    assert isinstance(messages[0], SystemMessage)
    return messages[0].content


def last_tool_result(messages) -> str:
    return [m for m in messages if isinstance(m, ToolMessage)][-1].content


# ---- tools change data through the services ------------------------------------------

def test_the_task_assistant_completes_a_task_and_says_what_changed(llm_ctx, fake):
    [rent] = add_tasks(llm_ctx, "Pay rent")
    fake.script("fake-large", tool_call("complete_task", task="pay rent"), "Done: Pay rent is marked complete.")
    reply = llm_ctx.chat.send("tasks", "I paid the rent")
    with llm_ctx.unit_of_work() as svc:
        assert svc.tasks.get(rent.id).status is TaskStatus.DONE
        assert svc.tasks.history(rent.id)[-1].actor == "agent:tasks"
    assert reply["actions"] == [{"action": "task.completed", "task_id": rent.id, "title": "Pay rent"}]
    assert reply["model"] == "fake-large" and reply["reason"] == "the default model"


def test_an_ambiguous_title_is_not_guessed(llm_ctx, fake):
    tasks = add_tasks(llm_ctx, "Draft the report", "Send the report", "Review report numbers")
    fake.script("fake-large", tool_call("complete_task", task="report"),
                lambda messages: f"Which one did you mean? {last_tool_result(messages)}")
    reply = llm_ctx.chat.send("tasks", "mark the report done")
    assert "Which one" in reply["reply"] and "ambiguous" in reply["reply"]
    assert all(o in reply["reply"] for o in ("Draft the report", "Send the report", "Review report numbers"))
    with llm_ctx.unit_of_work() as svc:
        assert all(svc.tasks.get(t.id).status is TaskStatus.OPEN for t in tasks)
    assert reply["actions"] == []


def test_a_rule_violation_comes_back_to_the_model_not_as_a_crash(llm_ctx, fake):
    fake.script("fake-large", tool_call("create_event", title="Bad", start="2026-12-18T10:00", end="2026-12-18T09:00"),
                lambda messages: last_tool_result(messages))
    reply = llm_ctx.chat.send("calendar", "add a meeting")
    assert reply["reply"].startswith("Error:") and "Nothing was changed" in reply["reply"]


def test_the_calendar_assistant_creates_events_in_the_users_time_zone(llm_ctx, fake):
    fake.script("fake-large", tool_call("create_event", title="Dentist", start="2026-12-18T10:00",
                                        end="2026-12-18T10:30"), "Booked.")
    reply = llm_ctx.chat.send("calendar", "dentist friday 10am")
    with llm_ctx.unit_of_work() as svc:
        event = svc.calendar.get(reply["actions"][0]["event_id"])
    assert event.start == datetime(2026, 12, 18, 10, 0, tzinfo=IST)


def test_each_assistant_gets_only_its_own_tools(llm_ctx, fake):
    for name in ("general", "tasks", "calendar", "personal"):
        llm_ctx.chat.send(name, "hello")
    general, tasks, calendar, personal = fake.tools_seen
    assert general == ["remember"]
    assert "complete_task" in tasks and "create_event" not in tasks
    assert "move_occurrence" in calendar and "complete_task" not in calendar
    assert {"list_memories", "forget", "search"} <= set(personal)


# ---- memories and style -----------------------------------------------------------------

def test_a_remembered_preference_reaches_every_assistant(llm_ctx, fake):
    fake.script("fake-large", tool_call("remember", fact="Never schedule meetings on Fridays"), "Noted.")
    first = llm_ctx.chat.send("personal", "remember never schedule on Fridays")
    llm_ctx.chat.send("calendar", "book a call with Ana next week")
    assert "Never schedule meetings on Fridays" in system_text(fake)
    with llm_ctx.unit_of_work() as svc:
        [memory] = svc.store.memories.list()
    assert memory.source == f"conversation:{first['conversation_id']}"


def test_answer_style_is_a_setting_per_assistant(llm_ctx, fake):
    config.save_config_value(llm_ctx.settings, "assistant_styles",
                             {"*": "Short answers, no lists.", "calendar": "Times in 24h."})
    llm_ctx.chat.send("general", "hi")
    assert "Short answers, no lists." in system_text(fake)
    llm_ctx.chat.send("calendar", "hi")
    assert "Times in 24h." in system_text(fake) and "Short answers" not in system_text(fake)


# ---- conversations: saved, continued, readable offline, shortened ----------------------

def test_a_conversation_continues_after_a_restart(llm_ctx, fake):
    first = llm_ctx.chat.send("general", "My cat is called Miso.")
    restarted = AppContext(llm_ctx.settings_manager, llm_ctx.engine, providers={"fake": fake})
    restarted.chat.send("general", "What is my cat called?", conversation_id=first["conversation_id"])
    sent = [m.content for m in fake.calls[-1][1][1:]]
    assert sent == ["My cat is called Miso.", "(fake-large) ok", "What is my cat called?"]


def test_conversations_can_be_read_when_no_model_can_answer(llm_ctx, fake):
    first = llm_ctx.chat.send("general", "yesterday's question")
    fake.script("fake-large", *[ProviderError("connection")] * 3)
    fake.script("fake-small", *[ProviderError("connection")] * 3)
    try:
        llm_ctx.chat.send("general", "are you there?", conversation_id=first["conversation_id"])
    except LLMExhaustedError as err:
        assert "offline" in str(err)
    messages = llm_ctx.chat.messages(first["conversation_id"])
    assert [m.content for m in messages] == ["yesterday's question", "(fake-large) ok", "are you there?"]


def test_answers_record_model_cost_and_prompt_version(llm_ctx, fake):
    reply = llm_ctx.chat.send("tasks", "hi")
    [user, answer] = llm_ctx.chat.messages(reply["conversation_id"])
    assert answer.meta["model"] == "fake-large" and answer.meta["cost_usd"] > 0
    assert answer.meta["prompt_version"] == prompt_version("tasks")
    with Session(llm_ctx.engine) as session:
        row = session.scalars(select(LlmCallRow)).one()
    assert (row.assistant, row.conversation_id, row.prompt_version) == ("tasks", reply["conversation_id"],
                                                                        prompt_version("tasks"))
    assert row.meta["context"]["tools"] == 6


def test_a_request_can_ask_for_a_specific_model(llm_ctx, fake):
    reply = llm_ctx.chat.send("general", "hi", model="fake-small")
    assert (reply["model"], reply["reason"]) == ("fake-small", "asked for in this request")


def test_long_conversations_are_summarised_in_the_background(llm_ctx, fake):
    config.save_config_value(llm_ctx.settings, "llm_context_messages", 4)
    conversation_id = None
    for n in range(3):
        conversation_id = llm_ctx.chat.send("general", f"message {n}", conversation_id=conversation_id)[
            "conversation_id"]
    sent = [m.content for m in fake.calls[-1][1][1:]]             # only the newest 4 were sent
    assert sent == ["(fake-large) ok", "message 1", "(fake-large) ok", "message 2"]
    assert llm_ctx.queue.counts()                                 # a summary job is waiting
    fake.script("fake-large", "User sent message 0; assistant said ok.")
    llm_ctx.worker.run_until_idle()
    conversation = llm_ctx.chat.conversation(conversation_id)
    assert conversation.summary == "User sent message 0; assistant said ok."
    llm_ctx.chat.send("general", "message 3", conversation_id=conversation_id)
    assert "User sent message 0" in system_text(fake)
    with Session(llm_ctx.engine) as session:
        assert "summarizer" in set(session.scalars(select(LlmCallRow.assistant)))


def test_a_model_that_never_stops_using_tools_is_cut_off(llm_ctx, fake):
    config.save_config_value(llm_ctx.settings, "llm_max_steps", 2)
    fake.script("fake-large", *[tool_call("list_tasks")] * 10)
    reply = llm_ctx.chat.send("tasks", "loop forever")
    assert "stopped after 2 steps" in reply["reply"] and reply["note"] == "step limit reached"


# ---- streaming ----------------------------------------------------------------------------

def test_a_streamed_answer_arrives_in_pieces_and_is_saved(llm_ctx, fake):
    fake.script("fake-large", "Tomorrow you have two meetings.")
    items = list(llm_ctx.chat.stream("calendar", "what's on tomorrow?"))
    assert items[0][0] == "conversation" and items[-1][0] == "done"
    text = "".join(i for i in items if isinstance(i, str))
    assert text == "Tomorrow you have two meetings." and len(items) > 3
    saved = llm_ctx.chat.messages(items[0][1]["conversation_id"])[-1]
    assert saved.content == text and saved.meta["model"] == "fake-large"


def test_a_stopped_stream_keeps_what_was_shown(llm_ctx, fake):
    fake.chunk_delay = 0.05                      # a slow model: still talking when the user presses stop
    fake.script("fake-large", "one two three four five six")
    stream = llm_ctx.chat.stream("general", "count")
    conversation = next(stream)[1]["conversation_id"]
    shown = [next(stream), next(stream)]
    stream.close()
    saved = llm_ctx.chat.messages(conversation)[-1]
    assert saved.content == "".join(shown).strip() and saved.meta["stopped"] is True
    with Session(llm_ctx.engine) as session:
        assert session.scalars(select(LlmCallRow.status)).all() == ["stopped"]
