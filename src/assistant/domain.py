"""Shared project terms: the records the assistant works with.

Every record carries `schema_version`. When a model changes shape in a later
release, we add an upgrade step below, so data saved by an older release
still opens ("a note she saved on the first day still has to open").

Rules shared by all records:
  - Times are timezone-aware (a time without a zone is rejected).
  - Text is kept exactly as given (emoji, accents, any script), stored as UTF-8.
"""
import re
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Callable, ClassVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateutil.rrule import rrule, rrulestr
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return uuid.uuid4().hex


class TaskStatus(str, Enum):
    OPEN = "open"
    DONE = "done"


class Record(BaseModel):
    """Fields every stored record has."""
    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    SCHEMA_VERSION: ClassVar[int] = 1  # overridden by each subclass; the CURRENT version

    id: str = Field(default_factory=new_id, min_length=1, max_length=64)
    schema_version: int = 1          # the SHAPE of the data (changes between releases)
    version: int = 1                 # the EDIT counter (goes up on every change; see M2)
    created_at: AwareDatetime = Field(default_factory=utc_now)
    updated_at: AwareDatetime = Field(default_factory=utc_now)
    deleted_at: AwareDatetime | None = None   # set = in the trash (soft-deleted)
    deleted_with: str | None = None           # e.g. "projects/<id>": trashed together with that record

    @model_validator(mode="after")
    def _stamp_version(self):
        # New objects are always saved in the current shape.
        object.__setattr__(self, "schema_version", type(self).SCHEMA_VERSION)
        return self


class Project(Record):
    SCHEMA_VERSION = 1
    name: str = Field(min_length=1, max_length=200)
    description: str = ""


class Note(Record):
    SCHEMA_VERSION = 2
    title: str = Field(min_length=1, max_length=500)
    body: str = ""
    tags: list[str] = []
    project_id: str | None = None


class Task(Record):
    SCHEMA_VERSION = 1
    title: str = Field(min_length=1, max_length=500)
    status: TaskStatus = TaskStatus.OPEN
    due: AwareDatetime | None = None
    notes: str = ""
    project_id: str | None = None


_UNTIL_UTC = re.compile(r"UNTIL=(\d{8}T\d{6})Z", re.IGNORECASE)


def parse_rule(rule_text: str, local_start: datetime, zone: ZoneInfo) -> rrule:
    """Read a repeat rule such as 'FREQ=WEEKLY;BYDAY=MO' (the iCalendar RRULE format).

    Repeats are worked out on the event's LOCAL wall-clock time (local_start has
    no tzinfo), so a 09:00 weekly meeting stays at 09:00 across clock changes.
    """
    text = rule_text.strip()
    text = text[6:] if text.upper().startswith("RRULE:") else text
    if "DTSTART" in text.upper() or "\n" in text:
        raise ValueError("give only the repeat rule (e.g. 'FREQ=WEEKLY;BYDAY=MO'); the start comes from the event")

    def utc_until_to_local(match):   # exports often say UNTIL=...Z (UTC); we need local time
        utc = datetime.strptime(match.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
        return "UNTIL=" + utc.astimezone(zone).strftime("%Y%m%dT%H%M%S")

    text = _UNTIL_UTC.sub(utc_until_to_local, text)
    try:
        parsed = rrulestr(text, dtstart=local_start)
        next(iter(parsed), None)     # some mistakes only show up when the first date is made
    except (ValueError, TypeError, KeyError) as err:
        raise ValueError(f"invalid repeat rule '{rule_text}': {err}") from None
    return parsed


class EventOverride(BaseModel):
    """A change to ONE occurrence of a repeating event: cancelled, or moved."""
    model_config = ConfigDict(extra="forbid")
    original_start: AwareDatetime          # which occurrence: its normal start time
    cancelled: bool = False
    start: AwareDatetime | None = None     # where it moved to (None = not moved)
    end: AwareDatetime | None = None

    @model_validator(mode="after")
    def _consistent(self):
        if self.cancelled and self.start is not None:
            raise ValueError("an occurrence is either cancelled or moved, not both")
        if (self.start is None) != (self.end is None):
            raise ValueError("a moved occurrence needs both start and end")
        if self.start is not None and self.end <= self.start:
            raise ValueError("moved occurrence must end after it starts")
        return self


class Event(Record):
    SCHEMA_VERSION = 1
    title: str = Field(min_length=1, max_length=500)
    start: AwareDatetime
    end: AwareDatetime
    timezone: str = "Asia/Kolkata"  # the zone the user thinks in for this event
    location: str = ""
    all_day: bool = False
    project_id: str | None = None
    rrule: str | None = None                   # None = happens once
    overrides: list[EventOverride] = []        # one-off changes to single occurrences

    @field_validator("timezone")
    @classmethod
    def _real_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            # ZoneInfo raises a KeyError-type error; pydantic only reports ValueError nicely.
            raise ValueError(f"unknown time zone '{value}'")
        return value

    @model_validator(mode="after")
    def _end_after_start(self):
        if self.end <= self.start:
            raise ValueError("event end must be after its start")
        if self.rrule:
            parse_rule(self.rrule, self.local_start().replace(tzinfo=None), ZoneInfo(self.timezone))
        elif self.overrides:
            raise ValueError("only repeating events can have per-occurrence changes")
        return self

    def local_start(self) -> datetime:
        return self.start.astimezone(ZoneInfo(self.timezone))

    def local_end(self) -> datetime:
        return self.end.astimezone(ZoneInfo(self.timezone))


class Message(Record):
    SCHEMA_VERSION = 1
    conversation_id: str
    role: str = Field(pattern="^(user|assistant|system)$")
    content: str = Field(max_length=200_000)
    # M5: for answers, which model wrote it and why, its cost, what the assistant
    # changed, and the prompt version. Older messages simply have {}.
    meta: dict = {}


class Conversation(Record):
    SCHEMA_VERSION = 1
    title: str = Field("Untitled conversation", max_length=500)
    # M5 (new fields have defaults, so data saved before M5 still opens unchanged):
    assistant: str = "general"                 # which assistant this conversation is with
    summary: str = ""                          # short version of the older messages...
    summary_upto: AwareDatetime | None = None  # ...covering every message up to this time


class Workflow(Record):
    """A user-defined routine. The definition language arrives in M9."""
    SCHEMA_VERSION = 1
    name: str = Field(min_length=1, max_length=200)
    definition: dict = {}


class Memory(Record):
    """Something the assistant remembers about the user (M7: with its evidence).

    status: active      used in answers
            conflict    disagrees with another memory or a document: used, but marked uncertain
            stale       not confirmed for memory_stale_days: kept, not used until confirmed
            expired     was only true until expires_at
            superseded  replaced by a newer memory (superseded_by)
    evidence: [{"source": "conversation:<id>/message:<id>" | "user" | "document:<ws>/<path>" ...,
                "quote": "...", "at": ISO time, "effect": "stated" | "confirmed" | "contradicted" | ...}]
    """
    SCHEMA_VERSION = 2
    content: str = Field(min_length=1, max_length=5000)
    source: str = ""                                  # where it came from first
    confidence: float = Field(1.0, ge=0.0, le=1.0)
    key: str = Field("", max_length=200)              # what it answers, e.g. "home_city": same key, same question
    kind: str = Field("fact", pattern="^(fact|preference|instruction)$")
    status: str = Field("active", pattern="^(active|conflict|stale|expired|superseded)$")
    evidence: list[dict] = []
    last_confirmed_at: AwareDatetime | None = None
    expires_at: AwareDatetime | None = None
    checked_at: AwareDatetime | None = None           # last compared with the user's documents
    superseded_by: str | None = None


# ---- Upgrades between schema versions --------------------------------------
# UPGRADES[(ModelName, from_version)] turns a dict of that version into the next.

def _note_v1_to_v2(data: dict) -> dict:
    # Release 1 stored the note text as "text" and had no tags.
    data = dict(data)
    data["body"] = data.pop("text", "")
    data.setdefault("tags", [])
    return data


def _memory_v1_to_v2(data: dict) -> dict:
    # M7 added evidence, status and the rest; an M5 memory was something the user said.
    data = dict(data)
    data.setdefault("evidence", [{"source": data.get("source") or "user", "quote": data.get("content", ""),
                                  "at": data.get("created_at"), "effect": "stated"}])
    return data


UPGRADES: dict[tuple[str, int], Callable[[dict], dict]] = {
    ("Note", 1): _note_v1_to_v2,
    ("Memory", 1): _memory_v1_to_v2,
}


def load_record(model: type[Record], data: dict) -> Record:
    """Open stored data of any older version as the current model."""
    version = data.get("schema_version", 1)
    if version > model.SCHEMA_VERSION:
        raise ValueError(f"{model.__name__} was saved by a newer version of the app "
                         f"(schema {version}, this app knows up to {model.SCHEMA_VERSION}). Please upgrade.")
    while version < model.SCHEMA_VERSION:
        data = UPGRADES[(model.__name__, version)](data)
        version += 1
        data["schema_version"] = version
    return model.model_validate(data)
