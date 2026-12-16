"""Settings: several sources, a clear winner, clear errors, and safe hot reload.

Priority, lowest to highest (a higher source wins):
  1. defaults written in this file
  2. <data_dir>/config.json      (the file a user or their own tool edits)
  3. .env file                   (personal secrets and machine setup)
  4. DA_* environment variables  (set by the shell, for this session)
  5. --set KEY=VALUE overrides   (one command, one run)

Exception: data_dir cannot come from config.json, because config.json lives
inside data_dir. It comes from sources 1, 3, 4 or 5 only.
"""
import difflib
import ipaddress
import json
import logging
import os
import re
from pathlib import Path
from typing import Callable, ClassVar, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, JsonConfigSettingsSource, SettingsConfigDict

from assistant.boundary import is_within
from assistant.redaction import SENSITIVE_KEY, register_secret

log = logging.getLogger("assistant.config")


def default_data_dir() -> Path:
    """Where user data lives unless the user chooses another place."""
    local_app_data = os.environ.get("LOCALAPPDATA")  # set on every Windows machine
    if local_app_data:
        return Path(local_app_data) / "DesktopAssistant"
    return Path.home() / ".local" / "share" / "desktop-assistant"


# The seed data lives on the user's other machine at this path.
# Override with DA_SEED_DIR on any other machine.
DEFAULT_SEED_DIR = Path(r"C:\Users\gramella\Downloads\assignment\assignment\seed-data")

# Settings that may change while the app runs. Everything else needs a restart.
RELOADABLE = {"log_level", "retention_days", "trash_days", "runs_keep_days", "default_model", "timezone",
              "workspaces", "include_hidden_files", "rate_limit_per_minute", "max_request_bytes",
              "max_file_bytes", "hooks", "max_background_jobs", "job_max_attempts",
              "job_retry_base_seconds", "job_retry_max_seconds", "paused_job_kinds",
              "missed_grace_minutes", "max_upload_bytes", "llm_max_retries", "llm_retry_wait_seconds",
              "llm_timeout_seconds", "llm_retry_on", "llm_fallback_on", "llm_fallback_models",
              "llm_max_output_tokens", "llm_context_messages", "llm_max_steps", "assistant_models",
              "assistant_styles", "assistant_workspaces", "knowledge_embedder", "knowledge_chunk_size",
              "knowledge_chunk_overlap", "knowledge_top_k", "knowledge_min_relevance",
              "knowledge_conflict_check", "knowledge_max_file_bytes",
              "user_name", "user_aliases", "run_max_revisions", "run_min_branch_success", "run_max_steps",
              "presentation_brand", "presentation_max_slides", "memory_auto_learn", "memory_learn_delay_minutes",
              "memory_min_confidence", "memory_stale_days", "memory_check_documents"}

# What local scripts can subscribe to (see hooks.py). "*" means everything.
HOOK_EVENTS = {"task.created", "task.updated", "task.completed", "task.reopened", "task.deleted",
               "task.restored", "event.created", "event.updated", "event.deleted", "event.restored",
               "reminder.due", "briefing.ready", "event.starting", "upload.stored", "job.dead",
               "commitment.slipping", "*"}

# The kinds of background job (see jobs.py and job_handlers.py).
JOB_KINDS = {"hook.deliver", "reminder", "daily_briefing", "event_alerts", "retention",
             "import.seed", "upload.check", "conversation.summarize", "knowledge.index",
             "knowledge.refresh", "knowledge.conflicts", "knowledge.rebuild",
             "run.execute", "memory.learn", "memory.maintain", "commitments.review"}       # M7

# The assistants (M5). See assistant/agents/.
ASSISTANTS = {"general", "personal", "calendar", "tasks",
              "docs", "research", "tables"}           # M6: over the user's documents

# M7: multi-step runs (see assistant/runs/). Their model calls are recorded under these
# names, and assistant_models / assistant_workspaces may name them too.
RUN_KINDS = {"meeting", "presentation", "email"}
MODEL_USERS = ASSISTANTS | RUN_KINDS | {"memory"}

# How a model call can fail (see llm/errors.py). Used to choose what is retried
# on the same model and what moves on to the next model.
LLM_ERROR_KINDS = {"timeout", "rate_limited", "overloaded", "server_error", "connection",
                   "credit_exhausted", "auth", "model_not_found", "invalid_request", "bad_output",
                   "unknown"}


class HookConfig(BaseModel):
    """One local script to tell about changes, e.g.
    {"events": ["task.completed"], "command": ["python", "C:/scripts/on_done.py"]}"""
    model_config = ConfigDict(extra="forbid")
    events: list[str] = Field(min_length=1)
    command: list[str] = Field(min_length=1)        # program + arguments; never run through a shell
    timeout_seconds: int = Field(10, ge=1, le=300)

    @field_validator("events")
    @classmethod
    def _known_events(cls, value: list[str]) -> list[str]:
        unknown = set(value) - HOOK_EVENTS
        if unknown:
            raise ValueError(f"unknown event(s) {sorted(unknown)}; choose from {sorted(HOOK_EVENTS)}")
        return value


class SettingsError(Exception):
    """A setting is wrong. The message says which one and how to fix it."""


class MissingApiKeyError(SettingsError):
    """An AI feature was used but no API key was configured."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="DA_",            # DA_LOG_LEVEL -> log_level
        env_file_encoding="utf-8",
        extra="forbid",              # unknown names (typos) are errors, not silently ignored
        validate_default=True,
    )

    # --- restart required ---
    data_dir: Path = Field(default_factory=default_data_dir)
    seed_dir: Path = DEFAULT_SEED_DIR
    host: str = "127.0.0.1"          # only this machine can connect
    port: int = Field(8765, ge=1024, le=65535)
    anthropic_api_key: SecretStr | None = None
    api_token: SecretStr | None = None

    # --- reloadable while running ---
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    retention_days: int = Field(365, ge=1, le=36500)   # finished tasks, idle chats, old history
    trash_days: int = Field(30, ge=1, le=3650)          # deleted items can be restored this long
    runs_keep_days: int = Field(30, ge=1, le=3650)      # observability run folders
    default_model: str = Field("claude-sonnet-5-5", min_length=1)
    timezone: str = "Asia/Kolkata"
    # The access boundary: name -> folder. File operations happen ONLY inside these.
    workspaces: dict[str, Path] = {}
    include_hidden_files: bool = False                   # files/folders starting with "."
    rate_limit_per_minute: int = Field(300, ge=1, le=100_000)
    max_request_bytes: int = Field(1_000_000, ge=1024)   # biggest request body the API accepts
    max_file_bytes: int = Field(5_000_000, ge=1024)      # biggest file the API reads or writes
    hooks: dict[str, HookConfig] = {}
    # Background work (M4)
    max_background_jobs: int = Field(2, ge=1, le=4)       # jobs running at once; requests never wait for these
    job_max_attempts: int = Field(5, ge=1, le=20)         # then the job is "dead" and waits for the user
    job_retry_base_seconds: float = Field(5.0, ge=0.01, le=3600)   # wait after the 1st failure; doubles each time
    job_retry_max_seconds: float = Field(900.0, ge=0.01, le=86400)
    paused_job_kinds: list[str] = []                      # e.g. ["import.seed"]: queued, but not started
    missed_grace_minutes: int = Field(10, ge=1, le=1440)  # later than this counts as "missed"
    max_upload_bytes: int = Field(50_000_000, ge=1024)
    # Model calls (M5). default_model is above. All of these apply without a restart.
    llm_max_retries: int = Field(2, ge=0, le=10)              # extra tries on the SAME model
    llm_retry_wait_seconds: float = Field(1.0, ge=0, le=120)  # wait before the 1st retry; doubles each time
    llm_timeout_seconds: float = Field(60.0, ge=1, le=600)    # one call slower than this counts as failed
    llm_retry_on: list[str] = ["timeout", "rate_limited", "overloaded", "server_error", "connection",
                               "bad_output"]
    llm_fallback_on: list[str] = ["timeout", "rate_limited", "overloaded", "server_error", "connection",
                                  "bad_output", "credit_exhausted", "auth", "model_not_found"]
    llm_fallback_models: list[str] = ["claude-haiku-5-5"]     # tried in this order after the main model
    llm_max_output_tokens: int = Field(8192, ge=256, le=64000)
    llm_context_messages: int = Field(20, ge=2, le=500)       # recent messages sent; older ones are summarised
    llm_max_steps: int = Field(8, ge=1, le=50)                # model <-> tool rounds in one answer
    assistant_models: dict[str, str] = {}                     # e.g. {"tasks": "claude-haiku-5-5"}
    assistant_styles: dict[str, str] = {}                     # e.g. {"*": "short answers"}; "*" = all
    # Knowledge (M6): the user's documents, indexed locally.
    assistant_workspaces: dict[str, list[str]] = {}           # e.g. {"docs": ["research"]}; missing = all
    knowledge_embedder: Literal["auto", "minilm", "hash"] = "auto"   # auto: minilm if set up, else hash
    knowledge_chunk_size: int = Field(1000, ge=200, le=8000)  # characters per passage
    knowledge_chunk_overlap: int = Field(150, ge=0, le=2000)
    knowledge_top_k: int = Field(6, ge=1, le=30)              # passages given to an assistant per search
    knowledge_min_relevance: float = Field(0.35, ge=0.0, le=1.0)    # below this: "not in the documents"
    knowledge_conflict_check: bool = True                     # ask the model whether sources disagree
    knowledge_max_file_bytes: int = Field(25_000_000, ge=1024)

    # M7: runs and long-term memory
    user_name: str = ""                               # how the user appears in meeting transcripts
    user_aliases: list[str] = []                      # other ways ("Om", "me")
    run_max_revisions: int = Field(2, ge=0, le=5)     # self-check rounds per run
    run_min_branch_success: float = Field(0.5, ge=0.0, le=1.0)   # parallel steps: share that must succeed
    run_max_steps: int = Field(60, ge=10, le=500)     # LangGraph steps per run (stops loops)
    presentation_brand: str = "default"
    presentation_max_slides: int = Field(12, ge=3, le=40)
    memory_auto_learn: bool = True                    # learn facts about the user from conversations
    memory_learn_delay_minutes: int = Field(10, ge=0, le=1440)   # wait for the conversation to go quiet
    memory_min_confidence: float = Field(0.5, ge=0.0, le=1.0)    # below it: not used in answers
    memory_stale_days: int = Field(180, ge=1)         # unconfirmed this long (and not said by the user): stale
    memory_check_documents: bool = True               # compare memories with the user's documents

    # Set by load_settings() before building Settings (see settings_customise_sources).
    _config_file: ClassVar[Path | None] = None

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value):
        return value.upper() if isinstance(value, str) else value

    @field_validator("timezone")
    @classmethod
    def _real_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("not a known time zone name, e.g. 'Asia/Kolkata' or 'Europe/London'")
        return value

    @field_validator("host")
    @classmethod
    def _local_only(cls, value: str) -> str:
        if value == "localhost":
            return value
        try:
            if ipaddress.ip_address(value).is_loopback:
                return value
        except ValueError:
            pass
        raise ValueError("the API only listens on this machine: use 127.0.0.1, ::1 or localhost")

    @field_validator("workspaces")
    @classmethod
    def _valid_workspaces(cls, value: dict[str, Path]) -> dict[str, Path]:
        for name, path in value.items():
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
                raise ValueError(f"workspace name '{name}' may only use letters, digits, '-' and '_'")
            if not path.is_absolute():
                raise ValueError(f"workspace '{name}' must be a full path, got '{path}'")
        return value

    @field_validator("paused_job_kinds")
    @classmethod
    def _known_job_kinds(cls, value: list[str]) -> list[str]:
        unknown = set(value) - JOB_KINDS
        if unknown:
            raise ValueError(f"unknown job kind(s) {sorted(unknown)}; choose from {sorted(JOB_KINDS)}")
        return value

    @field_validator("llm_retry_on", "llm_fallback_on")
    @classmethod
    def _known_error_kinds(cls, value: list[str]) -> list[str]:
        unknown = set(value) - LLM_ERROR_KINDS
        if unknown:
            raise ValueError(f"unknown failure kind(s) {sorted(unknown)}; choose from {sorted(LLM_ERROR_KINDS)}")
        return value

    @field_validator("assistant_models")
    @classmethod
    def _known_assistants(cls, value: dict[str, str]) -> dict[str, str]:
        unknown = set(value) - MODEL_USERS
        if unknown:
            raise ValueError(f"unknown assistant(s) {sorted(unknown)}; choose from {sorted(MODEL_USERS)}")
        return value

    @field_validator("assistant_workspaces")
    @classmethod
    def _known_assistants_ws(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        unknown = set(value) - MODEL_USERS
        if unknown:
            raise ValueError(f"unknown assistant(s) {sorted(unknown)}; choose from {sorted(MODEL_USERS)}")
        return value

    @model_validator(mode="after")
    def _chunk_overlap_smaller(self):
        if self.knowledge_chunk_overlap >= self.knowledge_chunk_size:
            raise ValueError("knowledge_chunk_overlap must be smaller than knowledge_chunk_size")
        return self

    @field_validator("assistant_styles")
    @classmethod
    def _known_style_targets(cls, value: dict[str, str]) -> dict[str, str]:
        unknown = set(value) - ASSISTANTS - {"*"}
        if unknown:
            raise ValueError(f"unknown assistant(s) {sorted(unknown)}; use one of {sorted(ASSISTANTS)} or '*'")
        too_long = [k for k, v in value.items() if len(v) > 500]
        if too_long:
            raise ValueError(f"style for {too_long[0]} is longer than 500 characters")
        return value

    @model_validator(mode="after")
    def _workspaces_exclude_data_dir(self):
        # The assistant's own database, logs and keys must never be reachable as "files".
        for name, path in self.workspaces.items():
            if is_within(self.data_dir, path) or is_within(path, self.data_dir):
                raise ValueError(f"workspace '{name}' overlaps the assistant's data folder; choose another folder")
        return self

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings,
                                   dotenv_settings, file_secret_settings):
        # First in the tuple wins. This tuple IS our priority order.
        sources = [init_settings, env_settings, dotenv_settings]
        if cls._config_file is not None:
            sources.append(JsonConfigSettingsSource(
                settings_cls, json_file=cls._config_file, json_file_encoding="utf-8"))
        return tuple(sources)  # defaults are used when no source has a value

    # Folders derived from data_dir. Nothing else stores absolute paths,
    # so moving data_dir moves everything.
    @property
    def config_file(self) -> Path:
        return self.data_dir / "config.json"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def runs_dir(self) -> Path:
        return self.data_dir / "runs"

    @property
    def db_file(self) -> Path:
        return self.data_dir / "assistant.db"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"        # unfinished uploads; finished ones go into a workspace

    @property
    def knowledge_dir(self) -> Path:
        return self.data_dir / "knowledge"      # the vector store (Chroma) and the embedding model

    @property
    def flows_dir(self) -> Path:
        """M7 multi-step runs: checkpoints.sqlite (every step), artifacts/ (presentations), brands/."""
        return self.data_dir / "flows"


class _DataDirOnly(BaseSettings):
    """Reads ONLY data_dir, so we know where config.json is before reading it."""
    model_config = SettingsConfigDict(env_prefix="DA_", env_file_encoding="utf-8", extra="ignore")
    data_dir: Path = Field(default_factory=default_data_dir)


def _explain(err: ValidationError, env_file, config_file: Path) -> str:
    """Turn pydantic's error into a message a person can act on."""
    known = list(Settings.model_fields)
    lines = ["Your settings have a problem:"]
    for e in err.errors():
        name = ".".join(str(p) for p in e["loc"])
        if e["type"] == "extra_forbidden":
            bare = name.lower().removeprefix("da_")
            guess = difflib.get_close_matches(bare, known, n=1)
            hint = f" Did you mean '{guess[0]}'?" if guess else ""
            lines.append(f"  - '{name}' is not a known setting.{hint}")
        else:
            value = "[hidden]" if SENSITIVE_KEY.search(name) else repr(e.get("input"))
            lines.append(f"  - {name} = {value}: {e['msg']}")
    lines.append(f"Places to look: --set options, DA_* environment variables, "
                 f"{env_file or '(no .env)'}, {config_file}")
    return "\n".join(lines)


def _check_config_file(config_file: Path) -> None:
    """Catch the two config.json mistakes pydantic would report badly."""
    if not config_file.exists():
        return
    try:
        data = json.loads(config_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as err:
        raise SettingsError(f"{config_file} is not valid JSON "
                            f"(line {err.lineno}, column {err.colno}).") from None
    if isinstance(data, dict) and "data_dir" in data:
        raise SettingsError(f"data_dir cannot be set inside {config_file}, because that file lives "
                            "inside data_dir. Use DA_DATA_DIR in .env or the environment instead.")


def load_settings(env_file: str | Path | None = ".env", overrides: dict | None = None) -> Settings:
    """Build Settings from all sources. Raises SettingsError with a readable message."""
    overrides = overrides or {}
    data_dir = Path(overrides.get("data_dir") or _DataDirOnly(_env_file=env_file).data_dir)
    config_file = data_dir / "config.json"
    _check_config_file(config_file)
    Settings._config_file = config_file
    try:
        settings = Settings(_env_file=env_file, **overrides)
    except ValidationError as err:
        raise SettingsError(_explain(err, env_file, config_file)) from None
    finally:
        Settings._config_file = None
    for secret in (settings.anthropic_api_key, settings.api_token):
        if secret is not None:
            register_secret(secret.get_secret_value())
    return settings


def ensure_data_dirs(settings: Settings) -> None:
    """Create the data folders, or explain clearly why we cannot."""
    try:
        for folder in (settings.data_dir, settings.logs_dir, settings.runs_dir, settings.backups_dir,
                       settings.uploads_dir, settings.knowledge_dir, settings.flows_dir):
            folder.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        raise SettingsError(
            f"Cannot use data folder {settings.data_dir}: {err.strerror}. "
            "If you moved your data (for example to an external drive), make sure the drive "
            "is connected and DA_DATA_DIR points to the new place.") from None


def require_api_key(settings: Settings) -> str:
    """Return the API key, or stop with a clear message if it is missing."""
    if settings.anthropic_api_key is None or not settings.anthropic_api_key.get_secret_value().strip():
        raise MissingApiKeyError(
            "No Anthropic API key found. Add DA_ANTHROPIC_API_KEY=<your key> to the .env file "
            "in the project folder (see .env.example), then start again.")
    return settings.anthropic_api_key.get_secret_value()


def save_config_value(settings: Settings, key: str, value) -> None:
    """Change one value in config.json. Rolls back if the new value is invalid."""
    if key == "data_dir":
        raise SettingsError("data_dir cannot be stored in config.json; use DA_DATA_DIR.")
    path = settings.config_file
    old_text = path.read_text(encoding="utf-8") if path.exists() else None
    data = json.loads(old_text) if old_text else {}
    data[key] = value
    _write_atomically(path, json.dumps(data, indent=2, ensure_ascii=False))
    try:
        load_settings(env_file=None, overrides={"data_dir": settings.data_dir})
    except SettingsError:
        if old_text is None:
            path.unlink()
        else:
            _write_atomically(path, old_text)
        raise


def _write_atomically(path: Path, text: str) -> None:
    """Write to a temp file, then swap it in, so a crash never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


Listener = Callable[[Settings, set[str]], None]


class SettingsManager:
    """Holds the current settings and reloads safe ones when config.json changes."""

    def __init__(self, env_file: str | Path | None = ".env", overrides: dict | None = None):
        self.env_file = env_file
        self.overrides = overrides or {}
        self._settings = load_settings(env_file, self.overrides)
        self._stamp = self._file_stamp()
        self._listeners: list[Listener] = []
        self.pending_restart: set[str] = set()  # changed on disk, not applied yet

    def on_change(self, listener: Listener) -> None:
        """Register a function to call with (new_settings, changed_names)."""
        self._listeners.append(listener)

    @property
    def current(self) -> Settings:
        self.reload_if_changed()  # a cheap file check on every read
        return self._settings

    def _file_stamp(self):
        try:
            info = self._settings.config_file.stat()
            return (info.st_mtime_ns, info.st_size)
        except FileNotFoundError:
            return None

    def reload_if_changed(self) -> set[str]:
        """Apply changed reloadable settings. Returns the names that were applied."""
        stamp = self._file_stamp()
        if stamp == self._stamp:
            return set()
        self._stamp = stamp
        try:
            new = load_settings(self.env_file, self.overrides)
        except SettingsError as err:
            log.error("config.json changed but is invalid; keeping previous settings.\n%s", err)
            return set()
        old = self._settings
        changed = {name for name in Settings.model_fields if getattr(new, name) != getattr(old, name)}
        safe = changed & RELOADABLE
        self.pending_restart = changed - RELOADABLE
        if self.pending_restart:
            log.warning("These settings changed but need a restart to apply: %s",
                        ", ".join(sorted(self.pending_restart)))
        if safe:
            self._settings = old.model_copy(update={name: getattr(new, name) for name in safe})
            log.info("Settings reloaded without restart: %s", ", ".join(sorted(safe)))
            for listener in self._listeners:
                listener(self._settings, safe)
        return safe


_manager: SettingsManager | None = None


def init_settings(env_file: str | Path | None = ".env", overrides: dict | None = None) -> SettingsManager:
    """Create the single, app-wide SettingsManager."""
    global _manager
    _manager = SettingsManager(env_file, overrides)
    return _manager


def get_settings() -> Settings:
    """The current settings, anywhere in the app."""
    if _manager is None:
        init_settings()
    return _manager.current
