"""What the API accepts and returns. Separate Create / Update / Read shapes:

  Create: what a caller must/may send to make a record (no id, no version).
  Update: every field optional; only the fields sent are changed.
  Read:   what we send back (includes id, version, timestamps).
"""
from datetime import datetime
from typing import Generic, Literal, TypeVar

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from assistant.domain import TaskStatus

T = TypeVar("T")


class In(BaseModel):
    model_config = ConfigDict(extra="forbid")     # unknown fields are an error, not ignored


class Out(BaseModel):
    model_config = ConfigDict(extra="ignore")     # internal fields (e.g. deleted_with) are left out


# ---- tasks -----------------------------------------------------------------

class TaskCreate(In):
    title: str = Field(min_length=1, max_length=500)
    due: AwareDatetime | None = None
    notes: str = Field("", max_length=50_000)
    project_id: str | None = None


class TaskUpdate(In):
    title: str | None = Field(None, min_length=1, max_length=500)
    status: TaskStatus | None = None
    due: AwareDatetime | None = None
    notes: str | None = Field(None, max_length=50_000)
    project_id: str | None = None


class TaskRead(Out):
    id: str
    version: int
    title: str
    status: TaskStatus
    due: datetime | None
    notes: str
    project_id: str | None
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None = None


# ---- notes -----------------------------------------------------------------

class NoteCreate(In):
    title: str = Field(min_length=1, max_length=500)
    body: str = Field("", max_length=500_000)
    tags: list[str] = []
    project_id: str | None = None


class NoteUpdate(In):
    title: str | None = Field(None, min_length=1, max_length=500)
    body: str | None = Field(None, max_length=500_000)
    tags: list[str] | None = None
    project_id: str | None = None


class NoteRead(Out):
    id: str
    version: int
    title: str
    body: str
    tags: list[str]
    project_id: str | None
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None = None


# ---- calendar --------------------------------------------------------------

class EventCreate(In):
    title: str = Field(min_length=1, max_length=500)
    start: AwareDatetime
    end: AwareDatetime
    timezone: str | None = Field(None, description="IANA zone, e.g. Europe/London. Default: your settings.")
    location: str = ""
    all_day: bool = False
    rrule: str | None = Field(None, description="Repeat rule, e.g. FREQ=WEEKLY;BYDAY=MO")
    project_id: str | None = None


class EventUpdate(In):
    title: str | None = Field(None, min_length=1, max_length=500)
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    timezone: str | None = None
    location: str | None = None
    all_day: bool | None = None
    rrule: str | None = None
    project_id: str | None = None


class OverrideRead(Out):
    original_start: datetime
    cancelled: bool
    start: datetime | None
    end: datetime | None


class OccurrenceRead(Out):
    event_id: str
    title: str
    start: datetime
    end: datetime
    local_start: str = Field(description="start in the event's own time zone")
    timezone: str
    original_start: datetime
    recurring: bool
    moved: bool


class EventRead(Out):
    id: str
    version: int
    title: str
    start: datetime
    end: datetime
    timezone: str
    location: str
    all_day: bool
    rrule: str | None
    overrides: list[OverrideRead]
    project_id: str | None
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None = None
    clashes: list[OccurrenceRead] = Field([], description="Other events overlapping this one (a hint only)")


class OccurrenceCancel(In):
    original_start: AwareDatetime = Field(description="the occurrence's normal start (original_start)")


class OccurrenceMove(In):
    original_start: AwareDatetime
    start: AwareDatetime
    end: AwareDatetime


# ---- shared ----------------------------------------------------------------

class HistoryRead(Out):
    version: int
    action: str
    changed_fields: list[str]
    actor: str
    at: datetime


class SearchHitRead(Out):
    kind: str
    id: str
    title: str
    snippet: str


class Page(BaseModel, Generic[T]):
    """v2 list shape: items plus where the next page starts."""
    items: list[T]
    limit: int
    offset: int
    next_offset: int | None


# ---- files -----------------------------------------------------------------

class FileEntryRead(Out):
    name: str
    path: str
    is_dir: bool
    size: int | None


class FileRead(Out):
    workspace: str
    path: str
    text: str
    etag: str
    size: int


class FileWrite(In):
    text: str


# ---- hooks and settings ------------------------------------------------------

class HookDeliveryRead(Out):
    id: int
    hook: str
    event: str
    record_id: str
    status: str
    exit_code: int | None
    detail: str
    at: datetime


class ErrorBody(BaseModel):
    """Every error looks like this: {"error": {...}}."""
    code: str
    message: str
    run_id: str | None = None
    details: list | dict | None = None


# ---- background work (M4) ----------------------------------------------------

class JobRead(Out):
    id: int
    kind: str
    status: str
    priority: int
    payload: dict
    run_at: datetime
    attempts: int
    max_attempts: int
    reason: str
    last_error: str
    result: dict | None
    schedule_id: str | None
    cancel_requested: bool
    run_id: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class ImportCreate(In):
    """Import a folder laid out like the seed data: the configured seed folder, or one inside a workspace."""
    source: Literal["seed", "workspace"]
    workspace: str | None = None
    path: str = ""


class ScheduleCreate(In):
    kind: Literal["reminder", "daily_briefing"]
    name: str = Field(min_length=1, max_length=200)
    start: datetime = Field(description="First time it happens. Without a UTC offset it is a wall-clock time "
                                        "in `timezone`.")
    timezone: str = Field("local", description='"local" follows your timezone setting; or a zone name')
    rrule: str | None = Field(None, max_length=500, description='e.g. "FREQ=DAILY" or "FREQ=WEEKLY;BYDAY=MO"')
    text: str = Field("", max_length=2000, description="What a reminder says")


class ScheduleUpdate(In):
    enabled: bool


class ScheduleRead(Out):
    id: str
    kind: str
    name: str
    payload: dict
    start_local: str
    timezone: str
    rrule: str | None
    enabled: bool
    system: bool
    next_run: datetime | None
    next_run_local: str | None


class UploadCreate(In):
    workspace: str
    folder: str = ""
    filename: str = Field(min_length=1, max_length=200)
    size: int = Field(gt=0)
    sha256: str | None = None


class UploadRead(Out):
    id: str
    workspace: str
    folder: str
    filename: str
    size: int
    received: int
    status: str
    detail: str
    stored_path: str | None
    job_id: int | None
    created_at: datetime
    updated_at: datetime

