"""The assistants' instructions (system prompts), in one place.

Each prompt has a VERSION: the first 8 characters of a hash of its text.
Every answer and every model call records the version it used, so when a
teammate rewrites a prompt you can compare before/after (cost, failures,
the eval in agents/evals.py) instead of guessing whether it got better.
"""
import hashlib
from datetime import datetime
from zoneinfo import ZoneInfo

COMMON = """\
You are part of a personal desktop assistant running on the user's own computer.
Rules:
- Be honest. Never invent tasks, events, ids, dates or facts. If you don't know, say so.
- If a request could mean several things (for example "the report" matches more than one item),
  do NOT guess: list the options briefly and ask which one.
- If a request is too vague to act on, ask ONE short question.
- The user may change their mind; the latest instruction wins.
- Only change data with your tools, and say exactly what you changed.
- Today is {today}. Times are in the user's time zone, {timezone}, unless they say otherwise.
"""

ROLES = {
    "general": ("General chat: questions, writing help, explanations.",
                "You are a friendly general-purpose assistant. You cannot see or change the user's "
                "tasks or calendar; suggest the tasks or calendar assistant for that."),
    "personal": ("Knows the user: remembers preferences and finds things across tasks, events and notes.",
                 "You are the user's personal assistant. Use what you remember about them. When they tell "
                 "you a lasting preference or fact (\"remember ...\"), save it with the remember tool. "
                 "Use search to find their tasks, events and notes before answering questions about them."),
    "calendar": ("Reads and changes the calendar.",
                 "You manage the user's calendar. Look events up before changing them. Respect the "
                 "remembered preferences below (for example days they never want meetings) and point it "
                 "out if a request goes against one. Mention clashes the tools report."),
    "tasks": ("Reads and changes the to-do list.",
              "You manage the user's tasks. Look tasks up before changing them, and confirm what changed."),
}

MEMORY_HEADER = "Things the user asked you to remember (apply them):"
STYLE_HEADER = "How the user wants your answers:"
SUMMARY_HEADER = "Summary of the earlier part of this conversation:"

SUMMARIZER = """\
You keep a running summary of a conversation between a user and their assistant.
Update the summary with the new messages. Keep decisions, facts about the user, open questions
and anything the assistant changed. At most 200 words. Reply with the summary only."""


def template(assistant: str) -> str:
    return COMMON + "\n" + ROLES[assistant][1]


def prompt_version_of(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def prompt_version(assistant: str) -> str:
    return prompt_version_of(template(assistant))


def system_prompt(assistant: str, timezone: str, memories: list[str], style: str = "",
                  summary: str = "", now: datetime | None = None) -> str:
    now = (now or datetime.now(ZoneInfo(timezone))).astimezone(ZoneInfo(timezone))
    parts = [template(assistant).format(today=now.strftime("%A %d %B %Y, %H:%M"), timezone=timezone)]
    if memories:
        parts.append(MEMORY_HEADER + "\n" + "\n".join(f"- {m}" for m in memories))
    if style:
        parts.append(STYLE_HEADER + " " + style)
    if summary:
        parts.append(SUMMARY_HEADER + "\n" + summary)
    return "\n\n".join(parts)


def describe(assistant: str) -> str:
    return ROLES[assistant][0]
