---
title: "Local Desktop Assistant: Understanding Milestones 1 to 5"
subtitle: "A plain-language guide to what was built, why, and how the pieces fit together"
---

# How to use this guide

You copied the code in; this guide explains it. It assumes you know basic Python (functions, classes, `import`), but not databases, web APIs, background jobs or LLM tools. Each new idea is explained the first time it appears.

Read it in this order:

1. **Part A: The big picture.** What the project is, the rules it must follow, and the layers it is built from.
2. **Part B: Background ideas.** Short explanations of every tool and concept used (SQLite, FastAPI, LangGraph…).
3. **Part C: The project map.** Every folder and file, one line each.
4. **Parts D to H: One part per milestone (M1 to M5).** Each says:
   - what the brief asked for;
   - what we built, file by file;
   - **the flow**: what happens, step by step, when you use it;
   - the most important pieces of code, explained line by line.
5. **Part I: One request followed through every layer.**
6. **Part J: How the tests work.**
7. **Part K: Problems we hit and how we fixed them.**
8. **Part L: How to explain the project to a reviewer, with practice questions.**
9. **Part M: Glossary.**

Tip: keep VS Code open beside this guide. When a file is named, for example `src/assistant/config.py`, open it and look at the part being described. The code has many comments written for exactly this.

\newpage

# Part A: The big picture

## A.1 What we are building

The assignment is called **"Local Desktop Assistant: Backend and Agent Layer"**. It is the *back end* of a personal assistant that runs on your own computer. There is no screen or app in this project. Instead it provides:

- a **command-line tool** called `assistant` (you type `assistant check`, `assistant chat tasks "..."`, …);
- a **local web API**: a small web server on your own machine that other programs (a future UI, scripts, a browser) can call;
- **AI assistants** that understand requests like "move my dentist appointment to Friday" and change your calendar or tasks.

It manages your **tasks** (a to-do list), **calendar events**, **notes**, **conversations** with the assistant, **memories** (facts the assistant should remember about you) and **files** in folders you allow.

## A.2 The rules from the brief (they explain many design choices)

| Rule in the brief | What it means for the code |
|---|---|
| **Local-first** | Everything runs and is stored on your machine. Only calls to the AI model (Claude) leave it. That is why the docs page loads its files locally and the server listens only on `127.0.0.1`. |
| **SQLite only** (no Redis, Celery, Kubernetes, user roles) | One database file holds everything, even the background-job queue (M4). |
| **A single local API token** | One secret password (`DA_API_TOKEN`) protects the web API, rather than a system of users and logins. |
| **Bring your own LLM key** | You put your own Anthropic key in `.env`. When it is missing, the app shows a clear error instead of crashing. |
| **Never commit secrets** | Keys must never appear in git, logs or API answers. That is why the code has *redaction*: masking secrets before anything is written. |
| **Tests must not need the network or a live LLM** | The tests use temporary folders and a *fake* model. |
| **Milestones build on each other** | M5's assistants use M3's services, which use M2's database, which uses M1's settings. |
| **Per milestone: plan, gap log, design note, README, small commits, tag** | That is what is in `docs/` and what the git tags `m1`…`m5` mark. |

The 10 milestones are M1 settings and observability; M2 data layer; M3 services and local API; M4 background work; M5 LLM gateway and assistants; then M6 to M9 later. M10 is skipped.

## A.3 The layers: the single most important picture

Think of the project as a building. Each floor uses only the floor below it.

```
 ┌──────────────────────────────────────────────────────────────────┐
 │  WAYS IN:  command line (cli.py)   ·   local web API (api/)      │  M1, M3, M4, M5
 ├──────────────────────────────────────────────────────────────────┤
 │  ASSISTANTS (agents/):  chat, tools, prompts, LangGraph loop      │  M5
 │  LLM GATEWAY (llm/):    pick model, retry, fall back, record cost │  M5
 ├──────────────────────────────────────────────────────────────────┤
 │  BACKGROUND WORK:  job queue, worker, scheduler, uploads, feed    │  M4
 ├──────────────────────────────────────────────────────────────────┤
 │  SERVICES (services.py):  the rules for tasks, calendar, notes,   │  M3
 │                           files; one "unit of work" = one save    │
 ├──────────────────────────────────────────────────────────────────┤
 │  DATA LAYER: Store → Repositories → tables → SQLite file          │  M2
 ├──────────────────────────────────────────────────────────────────┤
 │  FOUNDATION: settings, logging, redaction, observability, records │  M1
 └──────────────────────────────────────────────────────────────────┘
```

Why layers? Because **a rule written once holds for everyone**. "An event must end after it starts" is checked in one place, whether the change comes from the API, a background job or an AI assistant. If each entry point wrote straight to the database, each would need its own copy of every rule, and the copies would drift apart.

\newpage

# Part B: Background ideas, explained simply

Skim this part now and come back when a word is unclear.

## B.1 Python project basics

- **Virtual environment (`.venv`)**: a private copy of Python and its libraries for this project, so it doesn't clash with other projects. We made it with `py -3.12 -m venv .venv`, because the project needs Python 3.12 (your system default was 3.14).
- **`requirements.txt`**: the exact list of libraries and versions (`fastapi==0.168.1` …). `pip install -r requirements.txt` installs the same versions on any machine. This is the "reproducible setup" the brief asks for.
- **`pyproject.toml`**: describes the project as a package. Its line `assistant = "assistant.cli:main"` creates the `assistant` command. `pip install -e .` installs the project in *editable* mode, so code changes take effect without reinstalling.
- **`src/assistant/`**: the package. `import assistant.config` loads `src/assistant/config.py`.

## B.2 Git words

- **commit**: a saved snapshot of the code with a message. Claude made the commits; you push.
- **push**: send your commits to GitHub (`git push origin main`).
- **tag**: a name stuck on one commit, e.g. `m5` = "the end of milestone 5". Push tags with `git push origin main --tags`.
- **`.gitignore`**: files git must never store: `.env` (secrets), `.venv`, data folders, the seed data.

## B.3 Settings, environment variables and `.env`

- An **environment variable** is a named value the operating system gives a program, e.g. `DA_LOG_LEVEL=DEBUG`. All of ours start with `DA_` ("desktop assistant").
- A **`.env` file** is a text file of such lines that the app reads at start-up. Secrets (API key, API token) go here. It is git-ignored.
- **`config.json`** is a settings file inside your data folder, for everyday changes.

## B.4 Databases in two minutes

- **SQLite** is a database stored in one file (`assistant.db`). No server to install.
- A **table** is like a spreadsheet: rows (records) and columns (fields). We have tables `tasks`, `events`, `notes`, `messages`, `jobs`, `llm_calls`, …
- **SQL** is the language to read and write tables (`SELECT * FROM tasks WHERE status='open'`).
- A **transaction** is a group of changes saved *all together or not at all*. If the laptop dies halfway, none of the group is saved. This is the key to "never half a change".
- An **ORM** (Object-Relational Mapper; we use **SQLAlchemy**) lets Python classes stand for tables (`TaskRow`), so you rarely write SQL by hand.
- A **migration** is a script that changes the *shape* of the database (adds a table or a column) in a controlled way, with a way back (downgrade). We use **Alembic**. Each migration has an id like `0005_llm_gateway`.
- **FTS5** is SQLite's built-in *full-text search*: find "report" inside note bodies quickly.

## B.5 Pydantic: data with rules

**Pydantic** classes describe data and check it:

```python
class Task(Record):
    title: str = Field(min_length=1, max_length=500)
    status: TaskStatus = TaskStatus.OPEN
    due: AwareDatetime | None = None
```

`Task(title="")` raises an error because the title is too short. `AwareDatetime` means "a date-time *with* a time zone"; a time without a zone is refused. We use pydantic for records (`domain.py`), settings (`config.py`) and API inputs (`api/schemas.py`).

## B.6 Web APIs in two minutes

- **HTTP** is how programs talk over the web. A **request** has a *method* (GET = read, POST = create, PATCH = change part, PUT = replace, DELETE = remove), a *path* (`/api/v2/tasks`), *headers* (extra information such as `Authorization`) and often a *body* (JSON data).
- A **response** has a **status code**: 200 OK, 201 Created, 202 Accepted ("started, will finish later"), 400 bad input, 401 not logged in, 404 not found, 409 conflict, 422 invalid, 429 too many requests, 500 server bug, 503 unavailable.
- **JSON** is the text format for data: `{"title": "Pay rent", "due": null}`.
- **FastAPI** is the Python library we use to build the API. You write a function and a decorator, e.g. `@router.get("/tasks")`, and FastAPI turns requests into function calls, checks the input with pydantic, and builds a docs page at `/docs`.
- **uvicorn** is the program that actually runs the web server (`assistant serve` starts it).
- **127.0.0.1** ("localhost") means *this computer only*. Other machines cannot connect.
- A **bearer token** is a password sent in the header `Authorization: Bearer <token>`.

## B.7 Threads and background work

- A **thread** is a second line of work running at the same time inside the same program. The worker (M4) uses threads so slow jobs don't block web requests.
- A **queue** is a waiting line of jobs. Ours is a database table, so it survives restarts.
- **SSE (Server-Sent Events)** is a simple way for the server to send text bit by bit over one HTTP response. It is used for streaming answers.
- A **WebSocket** is a connection that stays open in both directions. It is used for the live progress feed.

## B.8 LLMs in two minutes

- An **LLM** (large language model, here Claude) takes text in and gives text out. We call it over the internet through Anthropic's API, using your **API key**.
- Text is counted in **tokens** (roughly ¾ of a word, about 4 characters). You pay per million tokens, separately for **input** (what you send) and **output** (what it writes). For Sonnet 5.5 that is $2 per million in and $10 per million out.
- The model has no memory between calls. **Every call must re-send** the instructions (the *system prompt*) and the conversation so far. That's why long conversations cost more, and why we summarise.
- **Tools** (also called function calling): we describe functions to the model ("complete_task(task)"). Instead of answering, the model can reply "please call complete_task with task='Pay rent'". Our code runs the function and sends the result back; the model then writes the final answer. This is how an AI *changes data* safely: only through functions we wrote.
- **LangChain** is a library that gives every model provider the same Python interface (`model.invoke(messages)`).
- **LangGraph** builds the *agent loop* (model → tools → model → … → answer) as a small graph.
- **Streaming** means receiving the answer piece by piece as it is written, instead of all at the end.

## B.9 Testing

- **pytest** runs every function named `test_...` in the `tests/` folder. `assert x == y` fails the test if it isn't true.
- A **fixture** is setup code that tests ask for by name (e.g. `def test_x(engine):` receives a fresh database).
- A **fake** stands in for something real. Our `FakeProvider` pretends to be Claude, with scripted answers.

\newpage

# Part C: The project map

```
desktop-assistant/
├── .env.example            template for your .env (copy it, fill in the key and the token)
├── pyproject.toml          package description; creates the `assistant` command
├── requirements.txt        exact library versions
├── README.md               how to set up, configure, run
├── docs/                   plan + design note per milestone, gap-log.md, this guide
├── scripts/demo_m1.py … demo_m5.py   runnable walkthroughs in a throw-away folder
├── tests/                  pytest tests (fixtures/mini-seed = small made-up seed data)
└── src/assistant/
    ├── __main__.py         lets you run `python -m assistant`
    ├── cli.py              the command line: check, where, serve, chat, model, usage, …   (M1+)
    │
    ├── config.py           settings: sources, checks, hot reload, save to config.json     (M1)
    ├── redaction.py        masks secrets in text before it is written anywhere             (M1)
    ├── logging_setup.py    console log + JSON log file, both redacted                     (M1)
    ├── observability.py    "runs": one JSONL file per piece of work                       (M1)
    ├── domain.py           the records: Task, Note, Event, Message, Conversation, Memory   (M1)
    │
    ├── models.py           database tables (SQLAlchemy)                                  (M2+)
    ├── db.py               open the database, back up, migrate                            (M2)
    ├── migrations/versions/0001…0005   database shape changes, step by step               (M2+)
    ├── repository.py       one generic class: add/get/list/update/delete/history          (M2)
    ├── store.py            the Store: one transaction, all repositories, search           (M2)
    ├── retention.py        how long data is kept; preview and apply                       (M2)
    ├── seed_import.py      load the seed data folder                                     (M2)
    │
    ├── boundary.py         which folders may be touched (workspaces)                      (M3)
    ├── recurrence.py       repeating events, clashes, clock changes                       (M3)
    ├── services.py         the rules + AppContext (the running app's shared parts)        (M3+)
    ├── hooks.py            tell local scripts about changes                               (M3, M4)
    ├── api/
    │   ├── app.py          builds the FastAPI app, security, routers                      (M3)
    │   ├── routes.py       tasks, notes, events, calendar, files, search, settings        (M3)
    │   ├── schemas.py      shapes of API input/output                                     (M3+)
    │   ├── errors.py       one error format; exception → status code                      (M3+)
    │   ├── middleware.py   run id per request, rate & size limits, v1 deprecation         (M3)
    │   ├── idempotency.py  safe retries with Idempotency-Key                              (M3)
    │   ├── streaming.py    Server-Sent Events with stop                                   (M4, M5)
    │   ├── background.py   jobs, schedules, uploads, imports, briefing, feed              (M4)
    │   └── llm_routes.py   models, usage, assistants, conversations                       (M5)
    │
    ├── jobs.py             the job queue (a table)                                        (M4)
    ├── worker.py           runs jobs in threads                                          (M4)
    ├── limiter.py          how many jobs at once                                         (M4)
    ├── scheduler.py        repeating schedules, missed runs                              (M4)
    ├── job_handlers.py     what each job kind does                                       (M4)
    ├── briefing.py         the morning briefing text                                     (M4)
    ├── uploads.py          resumable uploads + safety checks                             (M4)
    ├── feed.py             live progress feed (for the WebSocket)                        (M4)
    ├── cache.py            remember computed results until data changes                  (M4)
    │
    ├── llm/                                                                               (M5)
    │   ├── catalog.py      models and prices (a table)
    │   ├── providers.py    turns a model id into a real Claude client
    │   ├── errors.py       failure kinds + the gateway's errors
    │   ├── gateway.py      THE door for every model call
    │   ├── usage.py        cost reports
    │   └── fake.py         pretend models for tests and demos
    └── agents/                                                                            (M5)
        ├── prompts.py      the assistants' instructions + versions
        ├── tools.py        what each assistant may do
        ├── chat.py         conversations, context, the LangGraph loop, summaries
        ├── evals.py        "is the new prompt better?" checks
        └── eval_cases.json the check cases
```

**Where your data lives** (the *data folder*, by default `%LOCALAPPDATA%\DesktopAssistant`; run `assistant where` to see it):

```
DesktopAssistant/
├── config.json        your settings (the app can edit this)
├── assistant.db       the SQLite database (everything)
├── backups/           copy of the database before each upgrade (newest 5 kept)
├── logs/              assistant.log (JSON lines)
├── runs/2026-12-16/   one .jsonl file per run (observability)
├── uploads/           unfinished uploads
└── evals.jsonl        history of `assistant eval` results
```

## C.1 How to run things

```powershell
cd <project folder>
py -3.12 -m venv .venv                 # once
.venv\Scripts\Activate.ps1             # every new terminal
pip install -r requirements.txt        # once, and after each pull that changes it
pip install -e .                       # once: creates the `assistant` command
copy .env.example .env                 # once, then edit .env:
#   DA_ANTHROPIC_API_KEY=sk-ant-...    (your key)
#   DA_API_TOKEN=...                   (paste the output of `assistant new-token`)

assistant check            # are the settings valid? shows the effective values
assistant where            # where data, logs and runs are
assistant db status        # database version
assistant seed-import      # load the seed data
assistant search report    # full-text search
assistant serve            # start the API; open http://127.0.0.1:8765/docs
assistant jobs             # background jobs
assistant model            # models, prices, which are usable
assistant chat tasks "what's due this week?"
assistant usage            # what the AI calls cost
assistant eval             # check the assistants (real calls, tiny cost)

pytest                     # all tests, offline
python scripts/demo_m5.py  # a walkthrough of M5 (no key needed)
```

\newpage

# Part D: Milestone 1 (Settings, logging, observability, shared records)

## D.1 What the brief asked for

A reproducible setup and secrets policy; settings from several sources with a clear order; clear errors for wrong settings; changing some settings without a restart; a data folder the user chooses; logs that never contain secrets; an **observability** system (a record of what the app did, with timings and cost); shared definitions of the records (Task, Note, Event…) that can change shape over the years; and offline tests.

## D.2 Settings (`config.py`)

### Five sources, a clear winner

A setting can come from five places. **A higher number wins:**

| # | Source | Example |
|---|---|---|
| 1 | default in `config.py` | `log_level = "INFO"` |
| 2 | `<data folder>/config.json` | `{"log_level": "WARNING"}` |
| 3 | `.env` | `DA_LOG_LEVEL=DEBUG` |
| 4 | environment variable in the shell | `$env:DA_LOG_LEVEL="ERROR"` |
| 5 | `--set` on the command line | `assistant --set log_level=DEBUG check` |

Example: config.json says WARNING and `.env` says DEBUG, so the result is DEBUG.

**How the code does it.** `Settings` is a pydantic-settings class. Each field is one setting with its type, default and limits:

```python
port: int = Field(8765, ge=1024, le=65535)    # must be between 1024 and 65535
anthropic_api_key: SecretStr | None = None      # SecretStr prints as **********
```

The method `settings_customise_sources` returns the sources **in priority order**: `init_settings` (the `--set` values), then environment variables, then `.env`, then `config.json`. Pydantic takes the first source that has a value.

**One tricky case: `data_dir`.** `config.json` lives *inside* the data folder, so the data folder can't be set in `config.json` (chicken and egg). `_DataDirOnly` reads `data_dir` first from the other sources, so we know where `config.json` is.

### Clear errors

`extra="forbid"` makes unknown names an error, so a typo is caught instead of silently ignored. `_explain()` rewrites pydantic's technical error into a message like:

```
Your settings have a problem:
  - 'retention_dys' is not a known setting. Did you mean 'retention_days'?
  - port = 80: Input should be greater than or equal to 1024
Places to look: --set options, DA_* environment variables, .env, C:\...\config.json
```

Secret values are shown as `[hidden]`.

### Hot reload: changing settings while the app runs

`SettingsManager` holds the current settings. Every time code asks for `manager.current`, it checks the **modification time and size** of `config.json` (very cheap). If the file changed:

1. it loads the new settings; if they are invalid, it keeps the old ones and logs the error;
2. it compares old and new;
3. settings in the `RELOADABLE` set (log level, retention days, model settings…) are applied at once;
4. the others (port, data folder, keys) are listed in `pending_restart`, and the log says "needs a restart";
5. *listeners* are told, e.g. the log level is changed immediately.

Why not reload everything? An open database or a listening port can't sensibly switch to a new path or port mid-run.

`save_config_value(settings, key, value)` changes one value in `config.json` safely:
- it writes a temporary file and swaps it in (an *atomic write*), so a crash never leaves half a file;
- it then re-loads to check the result is valid; if not, it puts the old file back (rollback).

### The missing key

`require_api_key()` raises `MissingApiKeyError` with a message saying exactly what to add to `.env`. In M5 the gateway raises the same kind of error when no model can be called for lack of a key.

## D.3 Redaction (`redaction.py`): secrets never get written

Everything written to a log or a run file goes through `redact(text)`:
- **known secret values** (the real API key and API token, registered when settings load) are replaced by `[REDACTED]`;
- **patterns that look like secrets** are replaced too: `sk-ant-...` (Anthropic keys), `Bearer xyz`, `api_key=xyz`, `token: xyz`, `password=...`.

`redact_dict()` also hides the value of any field whose *name* looks sensitive (`api_key`, `authorization`, …). In M5 we narrowed that name rule: it matches "token" but not "tokens", because `input_tokens: 1200` is a count, not a secret.

## D.4 Logging (`logging_setup.py`)

Two outputs: readable text in the console for people, and JSON lines in `logs/assistant.log` for tools. A redaction **filter** sits on every handler, so even an error traceback that happens to contain the key is masked.

## D.5 Observability (`observability.py`): "what did the app do?"

A **run** is one unit of work: one CLI command, one API request, one background job attempt, one streamed answer. Each run gets a random **run id** and its own file:

```
runs/2026-12-16/20261216T101530Z_cli.check_3f9a1c2b7d4e.jsonl
```

Each line is one JSON entry:

```json
{"ts": "2026-12-16T10:15:30.123+00:00", "run_id": "3f9a1c2b7d4e", "run_name": "cli.check",
 "event": "llm.call", "status": "ok", "duration_ms": 812.4, "cost_usd": 0.0021,
 "details": {"model": "claude-sonnet-5-5", "input_tokens": 1000}}
```

How it is used in code:

```python
with obs.run("cli.check"):               # start a run (writes run.start, then run.end)
    with obs.step("load_settings"):      # time a piece of work; records ok/error + duration
        ...
    obs.record("llm.call", cost_usd=0.002, details={...})   # one entry
```

Design points:
- `record()` **never raises**. Observability must never break the app; if the disk is full, it warns once.
- The current run is kept in a `ContextVar`, a variable that is separate for each concurrent request or thread. So two requests at the same time write into their own files.
- Times are UTC, so there are no clock-change surprises.
- `obs.detached_run()` and `record_to()` (added in M4) are for work that outlives one function call, like a stream.

## D.6 Shared records (`domain.py`)

All records inherit from `Record`, which gives every record:

| Field | Meaning |
|---|---|
| `id` | random unique id (uuid hex) |
| `schema_version` | the *shape* of the data (changes between releases) |
| `version` | the *edit counter* (+1 on every change; used in M2/M3) |
| `created_at`, `updated_at` | timezone-aware times |
| `deleted_at`, `deleted_with` | set when in the trash (M2) |

Then `Project`, `Note`, `Task`, `Event` (with `rrule` for repeats and `overrides` for single changed occurrences), `Message`, `Conversation`, `Workflow` and `Memory`.

**Records that change shape over the years.** Suppose release 1 stored a note's text as `text`, and release 2 renamed it `body` and added `tags`. `Note.SCHEMA_VERSION = 2`, and `UPGRADES[("Note", 1)]` converts a version-1 dict into version 2. `load_record()` applies upgrade steps one after another until the data is current. So a note saved on day one still opens years later. (The brief's "a note she saved on the first day still has to open".)

## D.7 The flow: what happens when you type `assistant check`

1. Windows runs the `assistant` command, created by `pyproject.toml`, which calls `cli.main()`.
2. `main()` reads the arguments with `argparse` (`check`, any `--set`).
3. `startup()`:
   - `init_settings()` builds the `SettingsManager` (all five sources merged and checked);
   - `ensure_data_dirs()` creates the data folders, or explains why it can't;
   - `setup_logging()` starts the console log and the file log, with redaction;
   - `obs.configure(runs_dir)` tells observability where to write.
4. `with obs.run("cli.check"):` starts a run file.
5. `cmd_check()` prints the effective settings (secrets hidden) and warns if the API key is missing.
6. If a setting was wrong, a `SettingsError` is caught in `main()`, printed without a traceback, and the exit code is 2.

\newpage

# Part E: Milestone 2 (The data layer)

## E.1 What the brief asked for

Lasting storage in SQLite for tasks, events, notes, conversations, workflows and memory; safe structure changes (migrations) with a way back; a data-access layer that hides storage; documented rules for linked records; full-text search; change history with restore; rules for two writers on one record; rules for how long data is kept.

## E.2 The layers inside the data layer

```
rest of the app ──► Store (store.py) ──► Repository (repository.py) ──► Row classes (models.py) ──► SQLite
                     │  one transaction       one per kind: tasks, notes…      tables
                     └─ takes and returns the pydantic records from domain.py
```

The rule: **outside the data layer, nobody writes SQL or uses Row classes.** They work only with `Task`, `Note` and so on. That is what "hides storage" means.

## E.3 Opening the database (`db.py`)

`init_db(settings)` does three things:

1. **Opens SQLite with safe settings ("pragmas"):**
   - `foreign_keys=ON`: links between tables are enforced (SQLite has this off by default!);
   - `journal_mode=WAL`: readers don't block the writer;
   - `synchronous=FULL`: data is truly on disk when a save finishes, so a battery cut can't corrupt it;
   - `busy_timeout=5000`: a second writer waits up to 5 s instead of failing at once.
2. **Backs up** the database file into `backups/` before any upgrade, keeping the newest 5.
3. **Migrates**: runs every Alembic migration not yet applied.

Every transaction starts with `BEGIN IMMEDIATE`, which takes the write lock at the start. That makes "check, then write" safe even with two writers.

## E.4 Migrations: the database shape, step by step

| Migration | What it adds |
|---|---|
| `0001_initial` | all the record tables, history, the search index |
| `0002_event_all_day` | `events.all_day` column, **and converts existing rows** (midnight-to-midnight events become all-day) |
| `0003_recurrence_idempotency_hooks` | repeats and overrides on events; tables for idempotency keys and hook deliveries |
| `0004_jobs_schedules_uploads` | jobs, schedules, uploads, `data_versions` counters + triggers (M4) |
| `0005_llm_gateway` | model catalog, model-call record, new conversation/message fields (M5) |

`assistant db status`, `assistant db upgrade` and `assistant db downgrade 0003_...` manage it. Each migration has `upgrade()` and `downgrade()`.

## E.5 `UTCDateTime`: a small but important detail

SQLite has no date-time type, and SQLAlchemy's default **silently drops the time zone**. Our `UTCDateTime` column type stores every time as fixed-width UTC text, `2026-03-06T18:00:00.000000+00:00`, and refuses a time without a zone. Fixed width means text order equals time order, so "older than X" queries work.

## E.6 The Repository: one class for every kind of record

`Repository(store, "tasks", TaskRow, Task, title_field="title", body_fields=("notes",))` gives:

| Method | What it does |
|---|---|
| `add(record, actor)` | insert; write history line "create"; update the search index |
| `get(id)` | read one (not in the trash), or raise `NotFoundError` |
| `list(limit, offset, **filters)` | read many, newest first |
| `update(id, changes, expected_version, actor)` | change some fields (see merge rules below) |
| `delete(id, actor)` | move to the trash (+ "cascade" children) |
| `undelete(id, actor)` | restore from the trash |
| `purge(id)` | remove forever |
| `history(id)` | all changes: who, when, which fields, a full copy |
| `get_version(id, n)`, `restore_version(id, n, …)` | see / bring back an old version (as a *new* version) |

`actor` records who made the change: `"user"`, `"seed-import"`, `"retention"`, `"agent:tasks"` (M5)… It appears in the history.

## E.7 Versions and the two-writers rule (optimistic merge)

Every record has `version`, starting at 1 and going up on each change. To change a record you must say which version you saw (`expected_version`).

Example timeline. A task is at version 3.

| Time | Phone (saw v3) | Laptop (saw v3) | Result |
|---|---|---|---|
| 1 | changes **title** → v4 | | saved |
| 2 | | changes **due date**, says "I saw v3" | different field from the phone's change, so **merged** → v5 has both |
| 3 | | changes **title**, says "I saw v3" | the *same* field the phone changed, so **ConflictError (409)**, nothing written |

Why not lock records while someone edits? Scripts, background jobs and forgotten browser tabs might never unlock. Merging different fields keeps everyone's work; refusing same-field clashes never silently loses an edit.

## E.8 History and restore

After each change, `record_history` stores a line: kind, id, version, action (create/update/delete/undelete/restore), which fields changed, **a full copy** (snapshot) and the actor. Restoring version 2 creates a *new* version with version 2's content, so nothing is ever overwritten. Old snapshots are upgraded with `load_record` when read, so even old shapes restore.

## E.9 Trash, restore and purge: the relationship rules

| When you… | tasks of a project | notes/events of a project | messages of a conversation |
|---|---|---|---|
| delete (to trash) | go with it | stay, still linked | go with it |
| restore | come back (only those that went with it) | unchanged | come back |
| purge (forever) | removed forever | stay; link cleared | removed forever |

`deleted_with = "projects/<id>"` remembers *which* parent took a child to the trash. Without it, restoring a project would also restore a task you had deleted separately. (We actually had this bug; see Part K.)

## E.10 Full-text search (`Store.search`)

A special FTS5 table `search_index` holds title and body text for projects, tasks, notes, events, conversations, messages and memories. It is updated **in the same transaction** as every write, so it can't drift from the data. `to_fts_query()` turns whatever you type into safe quoted prefix words: `rep` finds "report" and "reports", and characters like `(` or `AND` are treated as text, never as search syntax. A title match counts five times as much as a body match. Trash is never included.

## E.11 Retention (`retention.py`): how long data is kept

The rules are stored as plain sentences (`RULES`), shown by `assistant retention`:
- trash is removed after `trash_days` (30);
- finished tasks and idle conversations after `retention_days` (365);
- old history versions after 365 days (the latest is always kept);
- run folders after `runs_keep_days` (30);
- **notes, events, projects, workflows and memories are never removed automatically.**

M4 and M5 added rules for job rows, uploads and model-call records.

`preview()` shows what *would* be removed, optionally "within the next N days". `apply()` removes exactly that, in one transaction. Since M4 it also runs every night as a background job.

## E.12 Seed import (`seed_import.py`)

Loads the assignment's seed data (notes, tasks, calendar, conversations) from `seed_dir`. It is forgiving:
- it accepts several field names (title/name/subject…);
- times without a zone are read in your time zone;
- bad rows are skipped and reported, never fatal;
- seed ids are kept with a `seed-` prefix, so running it twice adds nothing new.

The seed data lives on your other machine at `C:\Users\gramella\Downloads\assignment\assignment\seed-data` (the default `seed_dir`). Tests use small made-up copies in `tests/fixtures/mini-seed/`.

## E.13 The flow: creating a note

```python
with open_store(engine) as store:                        # 1. opens a session, BEGIN IMMEDIATE
    note = store.notes.add(Note(title="Groceries"))      # 2. pydantic checks the Note
                                                         # 3. Repository: links valid? → INSERT row
                                                         # 4. history line "create" (full copy, actor "user")
                                                         # 5. search_index updated
# 6. leaving the `with` block: COMMIT (all of it saved). On any error: ROLLBACK (none of it).
```

\newpage

# Part F: Milestone 3 (Service layer and local API)

## F.1 What the brief asked for

A service layer for calendar, tasks, notes and files; a local HTTP API with a docs page you can try; consistent and safe errors; access protection; a user-defined **access boundary** for files; protection against stale updates and repeated requests; repeating events with exceptions, time zones and clock changes; rate and size limits; API versioning with a plan to retire old versions; event hooks for local scripts; request-level observability; API tests without network.

## F.2 The service layer (`services.py`)

Services are plain Python classes with the application rules. They know nothing about HTTP:

| Class | Examples of what it does |
|---|---|
| `TaskService` | create, update (and notice "completed"/"reopened"), delete, restore, history |
| `NoteService` | create, update, versions, restore an old version |
| `CalendarService` | create/update events (returns **clashes**), occurrences in a time window, move or cancel one occurrence of a repeating event |
| `FileService` | list, read, write text files, always through the boundary |

**`AppContext`** is the running app's shared parts: settings manager, database engine, and (added later) the job queue, worker, scheduler, uploads, feed, cache, gateway and chat service. There is one per running app.

**`unit_of_work()`**: one transaction for one piece of work:

```python
with ctx.unit_of_work() as svc:               # one transaction starts
    task = svc.tasks.create("Send report")
    svc.tasks.update(task.id, {"status": "done"}, expected_version=task.version)
# end of block: everything is saved together. Hook jobs for "task.created" and
# "task.completed" were queued IN THE SAME transaction (M4), and run after the save.
```

The API, background jobs and AI assistants **all** go through this, so the rules hold for everyone.

## F.3 The local API (`api/`)

`create_app()` in `api/app.py` builds the FastAPI app:
- checks there is a real API token (at least 16 characters, not the `change-me` example), otherwise it refuses to start;
- creates the `AppContext`;
- installs error handlers, middleware and the routers (v1, v2, background, LLM);
- serves the `/docs` page with Swagger files **from your machine** (no internet);
- the *lifespan* starts the background worker when the server starts, and stops it at the end.

Main v2 endpoints (`api/routes.py`):

| Area | Endpoints |
|---|---|
| Tasks | `GET/POST /api/v2/tasks`, `GET/PATCH/DELETE /tasks/{id}`, `POST /tasks/{id}/restore`, `GET /tasks/{id}/history` |
| Notes | same pattern, plus `/notes/{id}/versions/{n}` and `.../restore` |
| Events | `POST /events`, `GET/PATCH/DELETE /events/{id}`, `POST /events/{id}/occurrences/move` and `/cancel`, `/restore` |
| Calendar | `GET /calendar?start=…&end=…` (repeats expanded) |
| Files | `GET /files` (workspaces), `GET /files/{workspace}?path=…`, `GET/PUT /files/{workspace}/content` |
| Other | `GET /search?q=…`, `GET/PATCH /settings`, `GET /hooks/deliveries`, `GET /health` |

## F.4 Who can reach the API (security)

1. **Only this computer.** Settings refuse any host other than 127.0.0.1, ::1 or localhost.
2. **The token.** Every `/api` request needs `Authorization: Bearer <DA_API_TOKEN>`. It is compared with `secrets.compare_digest` (constant time, so the timing gives no hints). A wrong or missing token gives 401.
3. **Host header check** (`TrustedHostMiddleware`): blocks *DNS rebinding*, where a web page you visit tricks your browser into calling local services.
4. **No CORS headers**, so other websites' scripts can't read the answers.
5. **The boundary** (F.7) for files.

## F.5 One error format (`api/errors.py`)

Every error looks the same:

```json
{"error": {"code": "conflict", "message": "…", "run_id": "3f9a1c2b7d4e", "details": {…}}}
```

- `code` is stable, for programs; `message` is for people.
- `run_id` points to the run file, for bug reports.
- Never included: stack traces, SQL, paths outside the boundary, or the values you sent (they might be secrets).

`_MAP` connects exception classes to status codes, e.g. `NotFoundError → 404 not_found`, `ConflictError → 409 conflict`, and in M5 `LLMExhaustedError → 503 llm_unavailable`. Any unexpected exception gives a generic `500 internal_error` (the details go only to the log).

## F.6 Stale updates and repeated requests

**ETag / If-Match (stale tab protection).** When you read a task, the response has `ETag: "3"` (its version). To change it you must send `If-Match: "3"`:
- without `If-Match` → **428 precondition_required**;
- your version is old, and the same fields changed → **409 conflict**, with `details.current_version`;
- your version is old, but other fields changed → merged (the M2 rule);
- for files, the ETag is a hash of the content; a stale one → **412**.

**Idempotency-Key (safe retries).** If your network drops after sending "create task", did it get created? Send the same request again with the same `Idempotency-Key: abc123` header. The server stored the first answer *in the same transaction* as the create, so it just replays that answer and nothing is created twice. The same key with a *different* request → 422 `idempotency_key_reused`.

## F.7 The access boundary (`boundary.py`): the most security-critical rule

You name allowed folders in `config.json`:

```json
{"workspaces": {"work": "C:/Users/you/Documents/work"}}
```

The rules:
1. **Name plus relative path, never a full path.** You ask for workspace `work`, path `drafts/report.md`.
2. **The real path is checked.** `..`, drive letters, `:` (Windows hidden streams) and NUL characters are refused. Links and junctions are followed first; the final real path must be inside the workspace. `os.path.commonpath` is used, so `workspace-old` doesn't count as inside `workspace`.
3. **Existence is not revealed.** Outside paths and missing paths give the same `404 path_not_available`.
4. **Hidden files** (names starting with `.`) are refused unless `include_hidden_files` is on.
5. **Listings show only allowed items.**
6. **Changing the boundary is deliberate**: only by editing `config.json`, never through the API (so a leaked token can't widen it). It can't include the assistant's own data folder.

## F.8 Repeating events (`recurrence.py`)

- An event can have an **RRULE**, the standard iCalendar repeat format: `FREQ=WEEKLY;BYDAY=MO` means every Monday.
- Repeats are expanded on **local wall-clock time** in the event's time zone: "every Monday at 9:00" stays at 9:00 local time even when daylight-saving time changes.
- Clock changes: a time that doesn't exist (the clock jumps forward) is moved later by the jump; a time that happens twice (the clock goes back) uses the first one.
- **Overrides**: moving or cancelling *one* occurrence is stored on the event, keyed by that occurrence's original start time.
- Changing the event's timing (start, end, zone, rule) clears the overrides, because they may point to occurrences that no longer exist.
- **Clashes**: creating or updating an event returns other events that overlap in real time.

## F.9 Limits and versioning (`api/middleware.py`)

- **Rate limit**: a *token bucket* (`rate_limit_per_minute`, 300). Too many requests → **429** with `Retry-After`.
- **Size limits**: request body too big → 413; no length given → 411; file too big → 413. All of these can be changed live.
- **Versioning**: `/api/v1` and `/api/v2` share the endpoints. v2 wraps lists in a page `{"items", "limit", "offset", "next_offset"}`. v1 is **deprecated**: its responses carry `Deprecation: true` and `Sunset: Wed, 30 Sep 2027`. New features (M4, M5) are added to v2 only.
- **Observability**: every request is a run, and the response header `X-Run-Id` gives its id.

## F.10 Hooks (`hooks.py`): telling your own scripts

In `config.json`:

```json
{"hooks": {"logger": {"events": ["task.completed"], "command": ["python", "C:/scripts/on_done.py"]}}}
```

When a task is completed, the script is run with the change as JSON on its *stdin*. Hooks run after the save, in the background, and every delivery is recorded (`GET /hooks/deliveries`, "what was each script told"). Since M4 each delivery is a background job with retries.

## F.11 The flow: life of `POST /api/v2/tasks`

```
Client: POST /api/v2/tasks   Authorization: Bearer …   {"title": "Pay rent"}
 1. uvicorn receives it, hands it to FastAPI
 2. TrustedHostMiddleware: is Host 127.0.0.1/localhost?            no → 400
 3. middleware (middleware.py): start a run (run id), check size, check rate limit → 413 / 429
 4. routes.py: require_token checks the bearer token               no → 401
 5. FastAPI + schemas.TaskCreate validate the JSON body            bad → 422 invalid_request
 6. route function: (Idempotency-Key? replay or store) →
       with ctx.unit_of_work() as svc:  svc.tasks.create("Pay rent", actor="user")
 7. services.TaskService.create → store.tasks.add → INSERT + history + search index
    + Change("task.created") → hook jobs queued in the same transaction
 8. COMMIT → the worker is woken → hook jobs run in the background
 9. response 201, body = the task as JSON, header ETag: "1", X-Run-Id: …
10. run file gets the request's duration and status code
```

\newpage

# Part G: Milestone 4 (Background work, streaming, uploads, the live feed)

## G.1 What the brief asked for

Stay responsive while slow work runs: many requests at once; answers that arrive bit by bit and can be stopped; big uploads that can resume; long imports; jobs that run reliably while the user is away (even when the laptop was off); failing jobs handled in a defined way; limits on how much runs at once; progress you can watch; caching. The scenario was Lena, away for a weekend.

## G.2 The job queue (`jobs.py`): a table, not Redis

Every piece of background work is a row in the `jobs` table:

| Column | Meaning |
|---|---|
| `kind` | what to do: `reminder`, `daily_briefing`, `event_alerts`, `retention`, `import.seed`, `upload.check`, `hook.deliver`, `conversation.summarize` |
| `payload` | the job's input (JSON) |
| `priority` | higher runs first (9 = the user is waiting … 1 = housekeeping) |
| `status` | see the diagram below |
| `run_at` | not before this time |
| `attempts`, `max_attempts` | how many tries so far / allowed |
| `reason` | **in words**, why it waits, was dropped or died: "retrying in 10s after…", "running late…" |
| `dedupe_key` | prevents two identical waiting jobs (a database index enforces it) |
| `lease_until` | while running: "alive until"; renewed by the worker |

The life of a job:

```
queued ──claim──► running ──success──► done
   ▲                 │
   └──retry later────┤ failure (attempts left; wait doubles: 5s, 10s, 20s … max 15 min)
                     ├──► dead       (no attempts left, or a permanent error; the user can retry)
                     └──► cancelled  (the user asked)
dropped: never ran (e.g. an alert missed while the laptop was off), with the reason
```

Why a table? The brief allows only SQLite. And a job can be added **in the same transaction** as the change that caused it (the *outbox pattern*): either both are saved or neither. Example: "task completed" and its hook delivery job.

**Claiming** a job is one short `BEGIN IMMEDIATE` transaction, so two threads can't take the same job. **Leases**: if the app crashes, the lease runs out and `recover()` puts the job back in the queue.

## G.3 The worker (`worker.py`) and the limiter (`limiter.py`)

- One **dispatcher thread** loops: renew leases, recover stale jobs, ask the scheduler for due work, claim jobs that may run, give them to a **thread pool** (at most 4 threads).
- The **WorkLimiter** allows `max_background_jobs` (default 2, live setting) at once in total, plus limits per kind (e.g. only 1 import at a time).
- Web requests run in FastAPI's own threads and **never wait** for the limiter.
- Each job attempt is an observability run.
- A running job can report progress (`job.progress(done, total, message)`) and check whether it was cancelled.
- `run_until_idle()` runs jobs immediately in tests, so tests don't have to wait for real time.

## G.4 The scheduler (`scheduler.py`): repeating work and missed runs

A **schedule** is "run this kind of job at these times": a start time, a time zone and an optional RRULE (e.g. a reminder every day at 07:00). Each schedule remembers `checked_until`, the time up to which it has already fired.

**The laptop was off.** On start-up the scheduler looks at what was missed between `checked_until` and now (at most 60 days back), and applies each kind's rule:

| Kind | Rule | Why |
|---|---|---|
| reminder | **run late** (marked late) | you still want to know, even late |
| daily_briefing | **merge** into one run covering all the missed days | one briefing beats three old ones |
| retention (clean-up) | **merge** | one clean-up does the work of all |
| event_alerts | **drop**, with one record giving the count and the reason | an alert for a meeting that already started is noise |

"Missed" means later than `missed_grace_minutes` (10). Time zone `local` follows your `timezone` setting when you travel; a fixed zone stays fixed.

Built-in system schedules: event alerts every 5 minutes, and housekeeping (retention) every night at 03:30.

## G.5 Resumable uploads (`uploads.py`)

1. `POST /api/v2/uploads {"workspace", "folder", "filename", "size", "sha256"?}` → an upload id.
2. `PUT /api/v2/uploads/{id}` with header `Upload-Offset: <bytes already sent>` and the next piece as the body. A wrong offset → 409 `offset_mismatch`, with the right offset.
3. If the connection drops, `GET /api/v2/uploads/{id}` says how much was `received`; continue from there.
4. When complete, an `upload.check` job inspects the file before it enters the workspace:
   - is the destination inside the boundary?
   - does the content match the type the name claims?
   - programs are refused;
   - Office files must be real and not *zip bombs* (tiny files that explode in size);
   - the checksum must match;
   - nothing existing is ever overwritten.

## G.6 Streaming with stop (`api/streaming.py`)

`GET /api/v2/briefing/stream` sends the briefing word by word as **Server-Sent Events**:

```
event: start   data: {"stream_id": "a1b2…"}
event: chunk   data: {"text": "Calendar "}
event: chunk   data: {"text": "today: "}
…
event: end     data: {"reason": "complete" | "stopped" | "client_left", "chunks": 42}
```

You stop it by closing the connection, or with `POST /api/v2/streams/{id}/stop` (a stop button elsewhere). Between pieces the server hands control back, so other requests keep being served. M5 reuses this for AI answers.

## G.7 The live progress feed (`feed.py`, WebSocket `/api/v2/feed`)

One WebSocket shows everything that happens: job queued, running, progress, done or dead; reminders; uploads; and in M5, model calls (topic `llm`).
- Filter with `?topics=jobs,uploads`.
- After reconnecting, `?since=<last seq>` replays what you missed.
- Authentication: the header `Authorization: Bearer …`, or for browsers (which can't set headers on WebSockets) the sub-protocols `bearer, <token>`. A token in the URL would end up in logs, so that isn't allowed.

## G.8 The cache (`cache.py`)

Expanding repeating events and building the briefing take work, so results are remembered. How do we know a cached result is out of date? A `data_versions` table holds a counter per table (tasks, events, notes). **Database triggers** raise the counter on every insert, update or delete, even from another program. A cached value remembers the counters it was built with; if they changed, it is rebuilt.

## G.9 The flow: a daily 07:00 reminder while the laptop was off all weekend

```
Friday:   POST /schedules {"kind":"reminder","start":"…07:00","rrule":"FREQ=DAILY","text":"Water plants"}
          → a schedules row, checked_until = now
Sat–Sun:  laptop off; nothing runs
Monday 09:00: `assistant serve` starts
  1. lifespan → ctx.start_background(): ensure system schedules exist; start the worker
  2. the worker's loop asks the scheduler: "what is due?"
  3. the scheduler sees Sat 07:00, Sun 07:00, Mon 07:00 were missed (later than 10 min grace)
     reminder kind = "run_late" → 3 reminder jobs, each with reason "running late: was due …"
     (a briefing would have been merged into ONE job; event alerts dropped with a record)
  4. checked_until = now (so they never fire twice)
  5. the dispatcher claims each job → thread pool → job_handlers.run_reminder
  6. run_reminder publishes on the feed (topic "reminders") and notifies hooks ("reminder.due")
  7. job → done; feed shows it; the run file records the attempt and its waiting time
```

## G.10 New M4 endpoints, in one table

| Endpoint | Purpose |
|---|---|
| `GET /api/v2/jobs`, `GET /jobs/{id}`, `POST /jobs/{id}/cancel`, `/retry` | see and control jobs |
| `GET /api/v2/queue` | counts, what's running, what's paused, next due |
| `POST /api/v2/imports` (202) | start a seed or workspace import in the background |
| `/api/v2/schedules` (CRUD), `/schedules/{id}/runs` | schedules and their runs |
| `/api/v2/uploads` POST/GET/PUT/DELETE | resumable uploads |
| `GET /api/v2/briefing/latest`, `/briefing/stream` | the morning briefing |
| `POST /api/v2/streams/{id}/stop` | stop a stream |
| `GET /api/v2/cache` | cache statistics |
| WebSocket `/api/v2/feed` | the live feed |
| CLI `assistant jobs [list|retry|cancel] [ID]` | the same from the command line |

\newpage

# Part H: Milestone 5 (The LLM gateway and the first assistants)

## H.1 What the brief asked for

- **One gateway** that every model call passes through, built with LangChain + LangGraph. Keys only from env/`.env`; never in code, database, logs or any API answer.
- Add and update models; list providers and models **with prices**, so cost can be calculated.
- A **default model**, used unless overridden, that the user can change. Changing a model is **checked first**: stop if it is unavailable or disabled; warn if it is notably stronger or more expensive.
- **Automatic fallback** to another model or provider on failure or timeout. Retry count, wait, which failures trigger fallback, and the order of alternatives are **user settings**.
- A **clear, distinct error** when every retry and fallback is used up, saying what was tried.
- A **record of every request**: input, output, tokens and cost, including failed attempts and fallbacks, plus a way to see the total cost.
- Four **assistants**: general chatbot, personalised assistant, calendar assistant, task assistant. Those that change data do it through the services.
- Tests with no live model, covering: fallback and retry, the exhausted error, default-change checks, cost and total, and keys never in responses or logs.
- Stretch: answer style per assistant; see which model handled a request and why.
- Scenario (Diego): prefers short answers; "the report" matches three things; vague requests and changes of mind; "remember never schedule on Fridays"; the provider is slow, gives odd output, rate-limits or runs out of credit; offline he wants yesterday's conversation; after a restart he continues it; a teammate rewrites the prompts; at month end he asks why simple questions cost a lot.

## H.2 The big picture of M5

```
 API (llm_routes.py) / CLI (chat, model, usage, eval)
       │
 ChatService (agents/chat.py)   saves messages, builds the context, runs the loop
       │
 LangGraph loop:   [model] ──"call a tool"──► [tools] (agents/tools.py) ──► services (M3) ──► DB
                      ▲                            │
                      └──────── tool result ───────┘
                   [model] ──"final answer"──► END
       │
 GatewayChatModel  (looks like a normal LangChain model, but…)
       │
 Gateway (llm/gateway.py)
   ├─ which models to try, and why
   ├─ skip models that can't be used
   ├─ call → on failure: classify → retry / fall back / stop
   ├─ record EVERY attempt → llm_calls table + run file + feed
   └─ providers (llm/providers.py): "anthropic" (real Claude) or "fake" (tests, demo)
```

## H.3 The model catalog (`llm/catalog.py`, table `llm_models`)

Models and prices are **data**, not code. Migration 0005 seeds:

| id | provider | tier | $ per million input | $ per million output |
|---|---|---|---|---|
| `claude-opus-5-5` | anthropic | 3 (large) | 4.00 | 20.00 |
| `claude-sonnet-5-5` | anthropic | 2 (medium) | 2.00 | 10.00 |
| `claude-haiku-5-5` | anthropic | 1 (small) | 0.10 | 0.50 |

**Cost formula** (`Catalog.cost`):

```
cost = input_tokens × input_price / 1,000,000  +  output_tokens × output_price / 1,000,000
e.g. Sonnet, 1000 in, 500 out:  1000×2/1e6 + 500×10/1e6 = 0.002 + 0.005 = $0.007
```

You can add models (`POST /api/v2/llm/models`) and change prices or disable a model (`PATCH /api/v2/llm/models/{id}`).

## H.4 Providers (`llm/providers.py`)

A provider turns a model id into a LangChain chat model:

```python
class AnthropicProvider:
    name = "anthropic"
    def problem(self, settings):          # None = usable; otherwise the reason
        if no key: return "no Anthropic API key: add DA_ANTHROPIC_API_KEY=… to .env and restart"
    def model(self, model_id, settings):
        return ChatAnthropic(model=model_id, anthropic_api_key=settings.anthropic_api_key,
                             max_retries=0,                       # ← the GATEWAY retries, not the SDK
                             default_request_timeout=settings.llm_timeout_seconds,
                             max_tokens=settings.llm_max_output_tokens, stream_usage=True)
```

Why `max_retries=0`? The SDK could retry by itself, but then we couldn't record each attempt, use the user's settings, or switch to another model. So the gateway owns all retrying.

The **fake provider** (`llm/fake.py`) has the same shape, but answers from a script, so tests can say "first fail with rate_limited, then answer 'Hello'".

## H.5 Failure kinds (`llm/errors.py`)

Every provider has its own exception classes. `classify(exception)` turns them into a few plain words, so settings can name them:

| kind | typical cause | retried on same model by default? | moves to next model by default? |
|---|---|---|---|
| `timeout` | slower than `llm_timeout_seconds` (60) | yes | yes |
| `rate_limited` | 429 too many requests | yes (waits at least `retry-after`) | yes |
| `overloaded` | 529 provider busy | yes | yes |
| `server_error` | 5xx | yes | yes |
| `connection` | offline / unreachable | yes | yes |
| `bad_output` | empty answer, or a tool call that isn't valid JSON ("odd output") | yes | yes |
| `credit_exhausted` | out of credit / spend limit | **no** | yes |
| `auth` | wrong key | no | yes |
| `model_not_found` | unknown model id | no | yes |
| `invalid_request` | our request is invalid (e.g. too long) | no | **no: fail at once** |
| `unknown` | anything else | no | no |

The defaults are in the settings `llm_retry_on` and `llm_fallback_on`; you can change them.

The gateway's errors for callers:

| Error | HTTP | When |
|---|---|---|
| `LLMExhaustedError` | 503 `llm_unavailable` | every retry and fallback failed; lists every attempt; "offline?" hint if all were connection errors |
| `LLMRequestError` | 502 `llm_error` | a failure that retrying won't fix |
| `LLMStreamBroken` | 502 | failed in the middle of a streamed answer |
| `MissingApiKeyError` | 503 `llm_not_configured` | no key, so no model can be called |
| `ModelUnavailableError` | 422 `model_unavailable` | a model change was refused |
| `ConfirmationNeeded` | 409 `confirmation_needed` | a model change needs `confirm=true` |

## H.6 The gateway's loop (`llm/gateway.py`), in plain words

**Step 1: the list of models to try, each with its reason** (`candidates()`):

1. the model asked for in this request → reason "asked for in this request"
2. the model set for this assistant (`assistant_models`) → "set for the tasks assistant"
3. the default model (`default_model`, Sonnet 5.5) → "the default model"
4. the fallbacks in order (`llm_fallback_models`, Haiku 5.5) → "fallback model #1"

Duplicates are removed (the first, most specific reason wins).

**Step 2: for each candidate:**

```
if it can't be used (not in catalog / disabled / provider has no key):
    note "skipped: <why>", go to the next model
try up to (1 + llm_max_retries) times:
    call the model
    check the output (empty? broken tool call? → bad_output)
    success  → record (tokens, cost) → return the answer + model + reason
    failure  → classify → record the failed attempt
        kind in llm_retry_on and tries left → wait (1s, 2s, 4s… at least retry-after, at most 60s), try again
        kind in llm_fallback_on            → next model, reason "used because X failed (kind)"
        otherwise                          → LLMRequestError immediately
nothing worked → LLMExhaustedError(every attempt)
(everything was skipped for lack of a key → MissingApiKeyError)
```

**Example timeline** (what the demo shows). Sonnet is overloaded three times:

| # | model | result | what the gateway does |
|---|---|---|---|
| 1 | claude-sonnet-5-5 | overloaded | wait 1 s, retry |
| 2 | claude-sonnet-5-5 | overloaded | wait 2 s, retry |
| 3 | claude-sonnet-5-5 | overloaded | no retries left; `overloaded` is in fallback_on → next model |
| 4 | claude-haiku-5-5 | ok | answer, reason: "fallback model #1; used because claude-sonnet-5-5 failed (overloaded)" |

All four attempts are rows in `llm_calls` with the same `request_id`.

**Step 3: recording** (`_record`). Every attempt is written to the `llm_calls` table **in its own transaction**, so it is kept even if the rest of the request fails. Each row holds:
- the time, request id, attempt number, assistant, conversation, provider, model;
- **reason**, status (ok/error/stopped), error kind and message;
- input/output tokens, whether they are estimated, cost, duration;
- the prompt version and run id;
- the **input and output text, redacted**, capped at 20,000 characters;
- `meta.context`: what the context was made of.

It also writes an `llm.call` line in the run file and a message on the live feed (topic `llm`).

**Step 4: how LangGraph uses it.** `GatewayChatModel` is a class that inherits LangChain's `BaseChatModel`. Its `_generate()` calls `gateway.invoke()`, and its `_stream()` calls `gateway.stream()`. So LangGraph thinks it is talking to an ordinary model, but every call goes through retries, fallbacks and recording. Its `trace` list collects which model answered and why.

## H.7 Changing models is checked

`Gateway.check_change(current, new)`:
- **stop** (`ModelUnavailableError`, 422) if the new model is not in the catalog, disabled, or its provider has no key;
- **warn** if it is a higher tier, or its input or output price is at least **1.5×** the current one. Then `ConfirmationNeeded` (409) lists the warnings, and you resend with `"confirm": true`.

Used by:
- `PUT /api/v2/llm/default {"model", "confirm"}` and `assistant model use ID [--yes]`;
- `PUT /api/v2/llm/fallbacks {"models": [...], "confirm"}`;
- `PUT /api/v2/assistants/{name}/model {"model": "…" | null, "confirm"}`.

The general `PATCH /api/v2/settings` **refuses** `default_model`, `assistant_models` and `llm_fallback_models`, so nobody can skip the check. The change is saved to `config.json`; if a `DA_DEFAULT_MODEL` in `.env` would hide it (env beats config.json), you get an error saying so.

## H.8 Usage and cost (`llm/usage.py`)

`GET /api/v2/llm/usage?since=2026-12-01T00:00:00Z` (or `assistant usage --days 30`) returns:

```json
{"total_cost_usd": 0.0146,
 "totals": {"calls": 20, "ok": 9, "failed": 11, "input_tokens": …, "output_tokens": …},
 "by_model":     [{"key": "claude-sonnet-5-5", "calls": …, "cost_usd": …, "avg_input_tokens": …}],
 "by_assistant": [...], "by_day": [...], "by_prompt_version": [...],
 "estimated_calls": 1}
```

`GET /api/v2/llm/calls?conversation_id=…&full=true` lists each attempt with its text.

**Diego's "why do simple questions cost a lot?"** `avg_input_tokens` per assistant shows that each question also sends the system prompt, the remembered facts, the tool descriptions and the recent conversation. Each call's `meta.context` (e.g. `{"history_messages": 6, "memories": 1, "tools": 6, "system_chars": 895}`) shows exactly what was sent. The model's thinking is also billed as output.

## H.9 The four assistants

| Assistant | Purpose | Tools |
|---|---|---|
| `general` | general chat, writing, explanations | `remember` |
| `personal` | knows you; finds things across your data | `remember`, `list_memories`, `forget`, `search` |
| `calendar` | reads and changes the calendar | `remember`, `list_events`, `find_events`, `create_event`, `move_event`, `move_occurrence` |
| `tasks` | reads and changes the to-do list | `remember`, `list_tasks`, `find_tasks`, `create_task`, `complete_task`, `update_task` |

**Prompts** (`agents/prompts.py`). Each system prompt is built from:
- the common rules: be honest, never invent ids, ask when ambiguous, ask one question when vague, the latest instruction wins, only change data with tools;
- today's date and your time zone;
- the assistant's role;
- the remembered facts;
- your style setting (`assistant_styles`, e.g. `{"*": "short answers"}`);
- the conversation summary.

The **prompt version** is the first 8 characters of a hash (SHA-256) of the prompt template. It is recorded on every call and answer.

**Tools** (`agents/tools.py`):
- Each tool opens `ctx.unit_of_work()` and calls the **M3 services** with actor `agent:<assistant>`, so the same rules apply as for the API, and history shows the assistant made the change.
- Errors (e.g. "end must be after start") are returned to the model as text ("Error: … Nothing was changed.") so it can correct itself, instead of crashing.
- Tools that change something accept an **id or a title**. `_pick()` resolves it: exact id → exact title → titles containing the words. **If more than one record matches, the tool returns the options and changes nothing:**

```json
{"ambiguous": true, "nothing_changed": true,
 "message": "'report' matches 3 open tasks. Ask the user which one.",
 "options": [{"id": "…", "title": "Draft the report"}, {"id": "…", "title": "Send the report"}, …]}
```

This is "the report matches three things" handled by code, not just by asking the model nicely.

**Memories.** Every assistant has the `remember` tool, and every system prompt lists all memories. So "remember never schedule on Fridays", told to *any* assistant, is seen by the calendar assistant. A memory's `source` says which conversation it came from.

**The LangGraph loop** (`build_graph` in `agents/chat.py`):

```python
graph = StateGraph(MessagesState)          # the state = the list of messages so far
graph.add_node("model", call_model)        # ask the model (through the gateway)
graph.add_node("tools", ToolNode(tools))   # run the tools the model asked for
graph.add_edge(START, "model")
graph.add_conditional_edges("model", tools_condition)   # tool calls? → "tools", else END
graph.add_edge("tools", "model")           # tool results go back to the model
```

`llm_max_steps` (8) limits the rounds. A model that never stops calling tools is cut off with "I stopped after 8 steps…".

## H.10 Conversations (`agents/chat.py`)

One turn of `ChatService.send(assistant, text, conversation_id=None, model=None)`:

1. **Save the user's message first.** If there's no `conversation_id`, a new conversation is created (titled from the first words). Because it's saved before any model call, it's there even if every model fails, and readable offline.
2. **Build the context**: system prompt + the summary of older messages + the newest `llm_context_messages` (20) messages.
3. **Run the LangGraph loop** with the gateway's model and this assistant's tools.
4. **Save the answer** with `meta`: model, all models used, reason, cost, `actions` (what was changed), prompt version, context.
5. If older messages no longer fit, **queue a `conversation.summarize` job** (M4 queue). It asks the model (as assistant `summarizer`, so its cost is recorded) to fold them into `conversation.summary`, up to `summary_upto`.

The answer you get back:

```json
{"conversation_id": "…", "message_id": "…", "reply": "Done: Pay rent is marked complete.",
 "model": "claude-sonnet-5-5", "reason": "the default model", "cost_usd": 0.0012,
 "actions": [{"action": "task.completed", "task_id": "…", "title": "Pay rent"}],
 "prompt_version": "db7f93c6", "context": {…}}
```

**Offline**: `GET /api/v2/conversations` and `/conversations/{id}/messages` only read SQLite. **After a restart**: send the `conversation_id`; the context is rebuilt from the database every turn, so nothing is lost.

**Message order fix**: each new message is made at least 1 microsecond later than the previous one, because Windows' clock can give two quick saves the same time.

## H.11 Streaming answers and the stop button

`POST /api/v2/assistants/{name}/chat/stream` returns Server-Sent Events: `start`, `conversation`, `chunk`…, `done` (model, cost, actions), `end`; or `error` if every model failed.

- **Fallback only before the first piece.** Once text is on screen, silently switching models would splice two answers together. So a failure after that ends the stream with `LLMStreamBroken`.
- **Stop really stops.** LangGraph runs the model in its own thread, so closing our side isn't enough. A stop switch (`threading.Event`) is checked after every piece, and the provider's stream is closed. What was shown is saved, marked `stopped`. The attempt is recorded as `stopped`, with *estimated* tokens (about 4 characters per token, marked `estimated`), because the provider still bills for what it produced.
- `streaming.py` now produces each piece in a worker thread (`asyncio.to_thread`), so the server stays responsive while the model writes.

## H.12 "Better or worse?": prompt versions and the eval

- Every call and answer records the prompt version, so `/llm/usage` → `by_prompt_version` compares cost and failures before and after a teammate's rewrite.
- `assistant eval` runs the cases in `agents/eval_cases.json`, for example "doesn't guess between three reports" or "remembers a preference". It uses the **real** model, but in a **scratch database** (a temporary copy with your settings and model catalog), so your real data is untouched. Each case has simple checks: which change was made (or none), words the answer must contain, a word limit. The results, with prompt versions and cost, are appended to `<data folder>/evals.jsonl`. Compare two lines to see whether things got better or worse. The eval's cost is recorded under assistant `eval:<name>`.

## H.13 New settings in M5 (all change live)

| Setting | Default | Meaning |
|---|---|---|
| `default_model` | `claude-sonnet-5-5` | changed only through the checked endpoints / `assistant model use` |
| `llm_fallback_models` | `["claude-haiku-5-5"]` | order of alternatives (checked) |
| `assistant_models` | `{}` | model per assistant (checked) |
| `llm_max_retries` | 2 | extra tries on the same model |
| `llm_retry_wait_seconds` | 1.0 | first wait; doubles |
| `llm_timeout_seconds` | 60 | slower = failed |
| `llm_retry_on` / `llm_fallback_on` | see H.5 | which failures retry / fall back |
| `llm_max_output_tokens` | 8192 | longest answer |
| `llm_context_messages` | 20 | recent messages sent |
| `llm_max_steps` | 8 | model ↔ tool rounds |
| `assistant_styles` | `{}` | e.g. `{"*": "short answers"}` |

## H.14 Diego's scenario, answered

| Situation | What happens in the code |
|---|---|
| prefers short answers | `assistant_styles {"*": "short answers"}` goes into every system prompt |
| "the report" matches three | `complete_task` returns the options and changes nothing; the model asks which |
| vague; changes his mind | the prompt says ask one question and the latest instruction wins; every change is in `actions` and can be undone through history (M2) |
| "remember never schedule on Fridays" | `remember` tool → Memory row → shown to every assistant |
| slow / odd output / rate limit | timeout, bad_output and rate_limited are retried, then fall back to Haiku; the answer's `reason` says why |
| out of credit | credit_exhausted isn't retried, it falls back at once; if all fail → 503 listing the attempts |
| offline, yesterday's conversation | reading conversations needs no model; asking gives 503 with an "offline" hint |
| continues after restart | send the `conversation_id`; the context is rebuilt from the database |
| teammate rewrote prompts | prompt versions recorded; usage by version; `assistant eval` pass rate and cost |
| month-end cost | `/llm/usage`: total, by model/assistant/day, average tokens sent; each call's context |

\newpage

# Part I: One request followed through every layer

**Diego types:** `assistant chat tasks "mark the report done"`, and there are three tasks with "report" in the title.

| # | Layer / file | What happens |
|---|---|---|
| 1 | `cli.py` | `main()` parses `chat tasks "…"`; `startup()` loads settings (M1), logging, observability; `obs.run("cli.chat")` starts a run file |
| 2 | `cli.py → services.AppContext` | builds the app parts: database engine (`db.init_db`, migrations up to 0005), queue, worker, **gateway**, **chat service** |
| 3 | `agents/chat.py: _start` | one unit of work: create the Conversation; save the user's Message (ordered time) → COMMIT |
| 4 | `agents/chat.py: _prepare` | read recent messages; `ToolBox` makes the tasks tools; read memories; build the system prompt (rules + date + role + memories + style); version `db7f93c6`; create `GatewayChatModel(assistant="tasks", …)`; build the LangGraph graph |
| 5 | LangGraph → `GatewayChatModel._generate` → `Gateway.invoke` | candidates: [sonnet "the default model", haiku "fallback #1"]; sonnet usable (key present) |
| 6 | `llm/providers.py` | `ChatAnthropic(model="claude-sonnet-5-5", max_retries=0, …)` with the 6 tool descriptions bound |
| 7 | internet → Claude | the model replies: "call `complete_task` with task='report'" |
| 8 | `gateway._record` | `llm_calls` row: ok, tokens, cost $0.00x, reason, prompt version, redacted text (own transaction); run-file line; feed message |
| 9 | LangGraph `ToolNode` → `tools.complete_task` | `unit_of_work`: list open tasks; `_pick("report")` finds 3 matches → returns `{"ambiguous": true, "options": […]}`, **nothing changed** |
| 10 | LangGraph → model again (steps 5–8) | the model sees the tool result and writes "Which one: Draft the report, Send the report, or Review report numbers?" |
| 11 | `chat._finish` | save the assistant Message with meta (model, reason, cost, actions=[], prompt version, context) |
| 12 | `cli.py` | prints the answer and `[claude-sonnet-5-5: the default model; $0.00…; conversation <id>]` |
| 13 | Diego | `assistant chat tasks "the one to Ana" --conversation <id>`: the context now includes the earlier turn; the model calls `complete_task("Send the report to Ana")` → 1 match → `TaskService.update(status=done, actor="agent:tasks")` → history line + hook job (M4) → answer "Done." with `actions: [task.completed]` |

If Sonnet were overloaded at step 7, the gateway would retry twice, then use Haiku, record all four attempts, and `reason` would say why. If there were no network at all, every attempt would fail with `connection`, Diego would get the "offline" error, and his message would still be saved.

\newpage

# Part J: How the tests work

Run `pytest`. The result at the end of M5 is **253 passed, 2 skipped** (the 2 skipped need the real seed folder, which exists only on your other machine).

**Isolation** (`tests/conftest.py`), applied to every test automatically:
- removes your own `DA_*` environment variables;
- runs in a temporary folder (so your real `.env` is never read);
- uses a temporary data folder.

So tests never touch your data or need the internet.

Useful fixtures:

| Fixture | Gives |
|---|---|
| `settings` | settings pointing at the temporary data folder |
| `engine` | a fresh, fully migrated database |
| `fake` | a `FakeProvider` (scripted pretend models) |
| `llm_ctx` | a full `AppContext` with fake models `fake-large` (default), `fake-small` (fallback), `fake-huge` (tier 3), no waiting between retries |

How a fake-model test reads:

```python
def test_when_retries_run_out_the_next_model_answers_and_says_why(llm_ctx, fake):
    fake.script("fake-large", *[ProviderError("rate_limited")] * 3)   # large fails 3 times
    result = llm_ctx.gateway.invoke(HI)
    assert result.model == "fake-small"
    assert result.reason == "fallback model #1; used because fake-large failed (rate_limited)"
```

What each test file covers:

| File | Covers |
|---|---|
| `test_config.py` | sources & priority, errors, hot reload, save/rollback |
| `test_logging_and_observability.py` | redaction, run files |
| `test_domain.py` | records, time zones, schema upgrades |
| `test_store.py` | CRUD, history, merge/conflict (with threads), trash rules, search |
| `test_migrations_and_retention.py` | upgrade keeps and converts data, downgrade, backups, retention |
| `test_boundary_and_recurrence.py` | path tricks, repeats, clock changes, clashes |
| `test_api.py` | token, errors, If-Match, idempotency, limits, v1/v2, hooks |
| `test_cli_and_seed.py` | CLI commands, seed import |
| `test_jobs.py` | queue, retries, dead jobs, leases, schedules, missed rules |
| `test_background_api.py` | uploads, imports, streaming, feed, responsiveness |
| `test_gateway.py` | retry, fallback, exhausted error, model checks, cost, streaming, **key never leaks** |
| `test_assistants.py` | tools via services, ambiguity, memories, style, restart, offline, summaries, stop |
| `test_llm_api.py` | M5 endpoints, error codes, no key in any response |
| `test_llm_cli_and_eval.py` | `model`, `usage`, `chat`, `eval` |

\newpage

# Part K: Problems we hit and how we fixed them

| Problem | Cause | Fix | Lesson |
|---|---|---|---|
| Restoring a project also restored a task deleted separately (M2) | "deleted together" was decided by equal timestamps; Windows' clock is coarse | an explicit `deleted_with` field | don't use times to mean "same action" |
| A hook test sometimes failed (M3) | two hook threads delivered out of order | deliver with one thread (later: queue jobs) | order matters for events |
| `DetachedInstanceError` after commit (M4) | reading a database object after its session closed | `expire_on_commit=False`; use plain dicts | finish reading before the session ends |
| WebSocket refusal test passed for the wrong reason (M4) | the test client sent `Host: testserver` | full `ws://127.0.0.1` URLs | check *why* a test passes |
| Timezone test ignored the change (M4) | an env var outranks config.json | tests write settings into config.json | remember the priority order |
| `assistant serve` couldn't host the WebSocket (M4) | missing `websockets` package | installed and pinned | |
| Token counts showed as `[REDACTED]` (M5) | the redaction rule matched "token" inside "input_tokens" | the rule now matches "token" but not "tokens" | |
| A stopped stream kept running (M5) | LangGraph runs the model in its own thread | a stop switch checked after every piece | |
| Messages came back in the wrong order (M5) | two saves in the same clock tick, then sorted by random id | each message at least 1 µs after the previous | Windows clock again |
| The eval couldn't find models (M5) | its scratch database had only the seeded catalog | copy the user's catalog into it | |
| Your other machine: circular `ImportError` | your local `boundary.py` contained cli.py's code; the branch was 21 commits behind | `git checkout -- src/assistant/boundary.py`, `git pull`, reinstall | compare with git before running |

\newpage

# Part L: Explaining the project to a reviewer

## L.1 The two-minute explanation

> "It's the back end of a personal assistant that runs entirely on the user's machine. It's built in layers. **M1** is the foundation: settings from five sources with a clear priority, hot reload, logs that mask secrets, and an observability system with one file per run. **M2** is the data layer: SQLite through a Store and Repositories, with migrations, full history with restore, optimistic merging of concurrent edits, a trash, full-text search and retention rules. **M3** puts a service layer on top, where all the rules live, and exposes it through a local FastAPI API, protected by a token, localhost only, with a strict folder boundary, stale-update protection and idempotent retries. **M4** adds background work without Redis: a job queue in SQLite with retries, dead jobs, schedules that handle missed runs, resumable uploads, streaming and a live WebSocket feed. **M5** adds one LLM gateway every model call goes through. It chooses the model and records why, retries and falls back according to user settings, records every attempt with tokens and cost, and checks model changes. On top of it are four LangGraph assistants that change data only through the services, refuse to guess when a request is ambiguous, and keep conversations that survive restarts and work offline for reading."

## L.2 Practice questions (answers are in this guide)

1. If `config.json` says `log_level=WARNING` and `.env` says `DEBUG`, which wins? (D.2)
2. Why can't `data_dir` be set in `config.json`? (D.2)
3. What is a "run", and where is its file? (D.5)
4. How does a note saved by an old release still open? (D.6)
5. What is a transaction, and why do we use `BEGIN IMMEDIATE`? (B.4, E.3)
6. Two people edit the same task at the same time: when is it merged, and when do you get 409? (E.7)
7. Why does `deleted_with` exist? (E.9, K)
8. What does the access boundary refuse, and why the same answer for "missing" and "forbidden"? (F.7)
9. What are `If-Match` and `Idempotency-Key` for? (F.6)
10. Why is the job queue a SQLite table? What is the outbox pattern? (G.2)
11. The laptop was off all weekend: what happens to reminders, briefings and alerts? (G.4)
12. How does the cache know it is out of date? (G.8)
13. Why does the gateway set `max_retries=0` on the SDK? (H.4)
14. Which failure kinds are retried, and which fall back? Why isn't credit_exhausted retried? (H.5)
15. Explain the exhausted error and what it contains. (H.5, H.6)
16. How is cost calculated? Calculate 1000 input + 500 output tokens on Sonnet. (H.3)
17. What happens when you switch the default to Opus? (H.7)
18. How does the code (not just the prompt) prevent acting on the wrong "report"? (H.9)
19. How does "remember never schedule on Fridays" reach the calendar assistant? (H.9)
20. Why are only the last 20 messages sent, and what happens to older ones? (H.10)
21. Why does streaming only fall back before the first piece? (H.11)
22. How would you tell whether a prompt rewrite made things better? (H.12)
23. How do tests avoid the network and the real model? (J)
24. Where could a secret leak, and what stops it? (D.3, D.4, H.6, `test_the_key_never_reaches_records_logs_or_errors`)

\newpage

# Part M: Glossary

| Word | Meaning here |
|---|---|
| **actor** | who made a change (`user`, `seed-import`, `agent:tasks`…); stored in history |
| **Alembic** | the tool that runs database migrations |
| **AppContext** | the running app's shared parts (settings, database, queue, worker, gateway, chat) |
| **assistant** | one of general, personal, calendar, tasks |
| **atomic write** | write a temp file, then swap it in, so there's never half a file |
| **boundary / workspace** | the folders the app may touch, by name |
| **candidate** | a model the gateway will try, with its reason |
| **catalog** | the table of models and prices |
| **clash** | two events overlapping in time |
| **context (LLM)** | everything sent to the model in one call |
| **ContextVar** | a variable separate per concurrent request/thread |
| **dead job** | a job that ran out of attempts; waits for the user to retry |
| **dedupe key** | stops two identical jobs waiting at the same time |
| **ETag / If-Match** | "this is the version I saw" protection against stale edits |
| **fake provider** | pretend models for tests and demos |
| **fallback** | trying the next model after one fails |
| **feed** | the live stream of progress messages (WebSocket) |
| **FTS5** | SQLite full-text search |
| **gateway** | the one door every model call goes through |
| **hook** | a local script told about changes |
| **hot reload** | applying changed settings without a restart |
| **idempotency key** | makes a retried request happen only once |
| **job / queue / worker** | background work / its waiting line / the threads that run it |
| **LangChain / LangGraph** | the model interface / the agent loop builder |
| **lease** | "I'm still working on this job until…"; lets crashed jobs be recovered |
| **memory** | a fact the assistant remembers about you |
| **migration** | a controlled change to the database's shape |
| **observability / run** | the record of what the app did / one unit of work and its file |
| **ORM** | Python classes standing for tables (SQLAlchemy) |
| **outbox pattern** | saving a job in the same transaction as the change that caused it |
| **override** | one changed or cancelled occurrence of a repeating event |
| **prompt / system prompt** | the instructions sent to the model with every call |
| **prompt version** | a short hash identifying the prompt's text |
| **provider** | where models come from (anthropic, fake) |
| **redaction** | replacing secrets with `[REDACTED]` before writing |
| **repository** | the class that reads and writes one kind of record |
| **retention** | rules for how long data is kept |
| **RRULE** | the iCalendar rule for repeats (`FREQ=WEEKLY;BYDAY=MO`) |
| **schema_version / version** | the shape of a record / its edit counter |
| **SecretStr** | a value that prints as `**********` |
| **service layer** | where the application rules live (`services.py`) |
| **SSE** | Server-Sent Events: text sent bit by bit |
| **Store** | the data layer's front door; one transaction |
| **token (API)** | the password for the local API |
| **token (LLM)** | a unit of text (~4 characters) used for pricing |
| **tool (LLM)** | a function the model may ask us to run |
| **transaction** | a group of changes saved all together or not at all |
| **trash / soft delete / purge** | deleted but restorable / deleting that way / deleting forever |
| **unit of work** | one transaction through the services (`ctx.unit_of_work()`) |
| **WAL** | SQLite mode where readers don't block the writer |
