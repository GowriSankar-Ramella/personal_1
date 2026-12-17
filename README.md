# Desktop Assistant: backend and agent layer

A local-first assistant backend. All data stays on your machine; the only
network traffic will be calls to the LLM provider (from M5 on).

## Setup (Windows, PowerShell)

Needs Python 3.12 and git.

```powershell
git clone <repo-url> desktop-assistant
cd desktop-assistant
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1          # if blocked: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
pip install -r requirements.txt
pip install -e .                      # makes the `assistant` package and command available
Copy-Item .env.example .env           # then put your own values in .env
assistant check                       # validates settings and shows the effective values
```

## Configuration

Every setting can come from five places. **A higher number wins.**

| # | Source | Example | Use it for |
|---|--------|---------|------------|
| 1 | Defaults in `src/assistant/config.py` | | sensible starting values |
| 2 | `<data folder>/config.json` | `{"log_level": "DEBUG"}` | everyday changes; what `assistant config-set` edits |
| 3 | `.env` in the folder you run from | `DA_ANTHROPIC_API_KEY=...` | secrets and machine setup (never committed) |
| 4 | Environment variables | `$env:DA_LOG_LEVEL="DEBUG"` | one terminal session |
| 5 | `--set KEY=VALUE` | `assistant --set log_level=DEBUG check` | one command only |

The only exception is `data_dir`. It cannot be set in `config.json`, because that file lives inside the data folder.

| Setting | Default | Changes while running? |
|---------|---------|-------------------|
| `data_dir` | `%LOCALAPPDATA%\DesktopAssistant` | no: restart |
| `seed_dir` | `C:\Users\gramella\Downloads\assignment\assignment\seed-data` | no: restart |
| `host`, `port` | `127.0.0.1`, `8765` | no: restart |
| `anthropic_api_key`, `api_token` | none | no: restart |
| `log_level` | `INFO` | **yes** |
| `retention_days` | `365` | **yes** |
| `trash_days` | `30` | **yes** |
| `runs_keep_days` | `30` | **yes** |
| `default_model` | `claude-sonnet-5-5` | **yes** (only through `PUT /api/v2/llm/default` or `assistant model use`: checked first) |
| `timezone` | `Asia/Kolkata` | **yes** |
| `workspaces` | none | **yes** (edit `config.json`; not through the API) |
| `include_hidden_files` | `false` | **yes** |
| `rate_limit_per_minute` | `300` | **yes** |
| `max_request_bytes`, `max_file_bytes` | `1000000`, `5000000` | **yes** |
| `hooks` | none | **yes** (edit `config.json`; not through the API) |
| `max_background_jobs` | `2` | **yes** |
| `job_max_attempts` | `5` | **yes** |
| `job_retry_base_seconds`, `job_retry_max_seconds` | `5`, `900` | **yes** |
| `paused_job_kinds` | none | **yes** (for example `["import.seed"]`) |
| `missed_grace_minutes` | `10` | **yes** |
| `max_upload_bytes` | `50000000` | **yes** |
| `llm_fallback_models` | `["claude-haiku-5-5"]` | **yes** (only through `PUT /api/v2/llm/fallbacks`: checked) |
| `assistant_models` | none | **yes** (only through `PUT /api/v2/assistants/{name}/model`: checked) |
| `llm_max_retries`, `llm_retry_wait_seconds` | `2`, `1.0` | **yes** (the wait doubles each retry) |
| `llm_timeout_seconds` | `60` | **yes** |
| `llm_retry_on` | timeout, rate_limited, overloaded, server_error, connection, bad_output | **yes** |
| `llm_fallback_on` | the above plus credit_exhausted, auth, model_not_found | **yes** |
| `llm_max_output_tokens` | `8192` | **yes** |
| `llm_context_messages` | `20` | **yes** (older messages are summarised) |
| `llm_max_steps` | `8` | **yes** (model ↔ tool rounds per answer) |
| `assistant_styles` | none | **yes** (for example `{"*": "short answers", "calendar": "24h times"}`) |
| `assistant_workspaces` | none (all workspaces) | **yes** (for example `{"docs": ["research"]}`: which workspaces each assistant may read) |
| `knowledge_embedder` | `auto` | **yes** (`minilm` once downloaded, else `hash`; then run `knowledge rebuild`) |
| `knowledge_chunk_size`, `knowledge_chunk_overlap` | `1000`, `150` | **yes** (the next index run re-splits every document) |
| `knowledge_top_k` | `6` | **yes** (passages per search) |
| `knowledge_min_relevance` | `0.35` | **yes** (below it: "the documents don't say") |
| `knowledge_conflict_check` | `true` | **yes** |
| `knowledge_max_file_bytes` | `25000000` | **yes** (bigger files are skipped, with the reason) |

Environment variable names are the setting name in capitals with a `DA_` prefix, for example `DA_RETENTION_DAYS`.

**Live changes.** When `config.json` changes, a running app picks up the "yes" settings the next time it reads its settings. Other changed settings are reported in the log as "needs a restart". If the edited file is invalid, the app keeps its old settings and logs the error.

**Moving your data.** Copy the data folder anywhere (for example, an external drive), then set `DA_DATA_DIR` in `.env` to the new location. Everything inside uses relative paths.

## Where things are

```powershell
assistant where
```

- `logs/assistant.log`: one JSON object per line, with secrets removed. The console shows the same entries in readable form.
- `runs/YYYY-MM-DD/<time>_<name>_<run_id>.jsonl`: the observability records. There is one file per run: a command, an API request, one attempt of a background job, a stream, and later an agent run. Every line has `ts`, `run_id`, `event`, `status`, `duration_ms`, `cost_usd` and `details`. Log lines carry the same `run_id`, so you can go from a log line to its run file.

## Your data (M2)

Everything lives in one SQLite file, `<data folder>/assistant.db`. Start-up creates it, or upgrades it to the latest structure after saving a backup in `backups/`.

```powershell
assistant seed-import                    # load the seed world from seed_dir (safe to run twice)
assistant search beacon report           # full-text search; accents and odd characters are fine
assistant retention                      # the data-keeping rules, and what they would remove now
assistant retention --days-ahead 7       # what will expire within a week
assistant retention --apply              # remove it
assistant db status                      # database structure version
assistant db downgrade 0001_initial      # go back one structure version (backup first)
```

**What deleting does.** A deleted item goes to the trash for `trash_days` days, and you can restore it. Deleting a project also moves its tasks to the trash; its notes and events stay. Deleting a conversation also moves its messages. See [docs/M2-design.md](docs/M2-design.md).

**Two edits at once.** Every change says which version it was based on. If the other edit touched different fields, both are kept. If it touched the same field, the later one is refused with a conflict, so nothing is silently overwritten.

## The local API (M3)

```powershell
assistant new-token            # paste the printed DA_API_TOKEN=... line into .env
assistant serve                # http://127.0.0.1:8765 - try it at http://127.0.0.1:8765/docs ("Authorize" with your token)
```

- **Only this machine can connect.** The API listens on 127.0.0.1, every `/api` request needs the token, and the Host header must be a local name. Someone on the same cafe wifi can't reach it.
- **Versions.** `/api/v2` is current. `/api/v1` still works but is deprecated: its responses carry `Deprecation` and `Sunset` headers.
- **Changing something.** Send `If-Match: "<version>"` (from the `ETag` header). An out-of-date copy gets `409 conflict`.
- **Retrying safely.** Add `Idempotency-Key: <unique id>` to writes; sending the same request again won't do it twice.
- **Errors** always look like `{"error": {"code", "message", "run_id", "details"}}`. The `run_id` matches the request's file in `runs/`.

Let the assistant use your files by naming workspaces in `config.json`:

```json
{
  "workspaces": {"work": "C:/Users/you/Documents/work"},
  "hooks": {"done-logger": {"events": ["task.completed"],
                            "command": ["python", "C:/scripts/on_done.py"]}}
}
```

File endpoints take a workspace name and a path inside it (`GET /api/v2/files/work/content?path=drafts/a.md`). Anything outside, such as `../`, full paths or links that point out, gets `404 path_not_available`. Hidden files are off unless `include_hidden_files` is true. Hooks receive the change as JSON on stdin after it is saved. `GET /api/v2/hooks/deliveries` shows what each script was told.

Repeating events use iCalendar rules (`"rrule": "FREQ=WEEKLY;BYDAY=MO"`) and keep their local time across clock changes. Use `/events/{id}/occurrences/move` or `/cancel` to change a single week, and `GET /api/v2/calendar?start=...&end=...` to read the expanded calendar.

## Background work (M4)

`assistant serve` also runs the scheduler and the background worker. Slow work never blocks a request. It becomes a **job**: the request answers `202 Accepted`, and you follow the job on the feed.

- **One live feed:** WebSocket `ws://127.0.0.1:8765/api/v2/feed?topics=jobs,uploads`, sending the header `Authorization: Bearer <token>`. Browsers send the sub-protocols `bearer, <token>` instead. Add `since=<seq>` after reconnecting to get what you missed.
- **Jobs:**
  - `GET /api/v2/jobs?status=dead` lists jobs; `GET /api/v2/queue` shows counts, what runs now and what is paused.
  - `POST /api/v2/jobs/{id}/cancel` and `.../retry` act on one job.
  - Every job has a `reason`, such as "running late…", "retrying in 10s…" or "dropped: …".
  - From the command line: `assistant jobs`, `assistant jobs retry 12`.
- **Schedules:** `POST /api/v2/schedules` with `{"kind": "reminder" | "daily_briefing", "name", "start": "2026-12-21T07:00", "timezone": "local", "rrule": "FREQ=DAILY", "text": "..."}`.
  - `"local"` follows your `timezone` setting when you travel.
  - Repeats keep their clock time across daylight-saving changes.
  - `GET /api/v2/briefing/latest` returns the morning briefing.
  - When the app was off, reminders run late, briefings merge into one, and "starting soon" alerts are dropped (with a record of why).
- **Uploads that resume:**
  - `POST /api/v2/uploads {"workspace", "folder", "filename", "size", "sha256"?}`.
  - Then `PUT /api/v2/uploads/{id}` with the header `Upload-Offset: <bytes sent so far>` and the next piece as the body.
  - After an interruption, `GET /api/v2/uploads/{id}` gives `received`; continue from there.
  - Files are checked (the content must match the type; no programs or zip bombs) before they appear in the workspace.
- **Imports:** `POST /api/v2/imports {"source": "seed"}` or `{"source": "workspace", "workspace", "path"}`. Cancel with `POST /api/v2/jobs/{id}/cancel`; running it again continues without duplicates.
- **Streaming:** `GET /api/v2/briefing/stream` sends the briefing word by word as Server-Sent Events. To stop, close the connection or `POST /api/v2/streams/{id}/stop`.

## Models and assistants (M5)

Put your key in `.env` as `DA_ANTHROPIC_API_KEY=...`. Without it, everything except the assistants still works, and the assistants answer with a clear `llm_not_configured` error.

- **Ask an assistant** (`general`, `personal`, `calendar` or `tasks`):
  - `POST /api/v2/assistants/tasks/chat {"message": "...", "conversation_id"?: "...", "model"?: "..."}`. The answer includes `model`, `reason` (why that model), `cost_usd` and `actions` (what was changed).
  - `.../chat/stream` returns the same answer as Server-Sent Events: `start`, `conversation`, `chunk`…, `done`, `end`.
  - From the command line: `assistant chat tasks "what's due this week?"`, with `--conversation ID` to continue.
- **Conversations:** `GET /api/v2/conversations` and `GET /api/v2/conversations/{id}/messages` read only the local database, so they work offline. Send `conversation_id` to continue a conversation, also after a restart.
- **Models:**
  - `GET /api/v2/llm/models` lists the catalog with prices, and says whether each model can be used and if not, why.
  - `POST /api/v2/llm/models` adds a model; `PATCH /api/v2/llm/models/{id}` changes its price, tier or `enabled`.
  - `GET /api/v2/llm/providers` lists the providers.
- **Changing the model is checked:**
  - `PUT /api/v2/llm/default {"model": "claude-opus-5-5"}` returns 422 if the model can't be used, and 409 `confirmation_needed` (with the warnings) if it is stronger or more expensive. Resend with `"confirm": true`.
  - The same check applies to `PUT /api/v2/llm/fallbacks` and `PUT /api/v2/assistants/{name}/model`.
  - From the command line: `assistant model`, `assistant model use claude-haiku-5-5 [--yes]`.
- **When the provider fails:** the gateway retries and then falls back, following the `llm_*` settings above. If nothing works you get 503 `llm_unavailable`, listing every model tried and why each failed.
- **Cost:**
  - `GET /api/v2/llm/usage?since=2026-12-01T00:00:00Z` (or `assistant usage --days 30`) gives the total, by model, assistant, day and prompt version, with the average tokens sent per answered call.
  - `GET /api/v2/llm/calls?conversation_id=...&full=true` lists every attempt: its input and output (redacted), tokens, cost, and why that model was used.
- **Did a prompt change help?** `assistant eval` runs `src/assistant/agents/eval_cases.json` against your configured model in a scratch database. These are real calls that cost a little, and the cost is recorded. It appends the pass rate, cost and prompt versions to `<data folder>/evals.jsonl`.

## Your documents (M6)

The assistants can answer from your own files, with sources, inside the workspaces you allowed.

- **Once, optionally:** `assistant knowledge setup-model` downloads the local MiniLM embedding model (about 80 MB). Without it a simpler built-in embedder is used. Your documents are never sent anywhere to be embedded.
- **Index a folder** (it must be inside a workspace; see `workspaces` above):
  - `assistant knowledge add research [subfolder] --exclude "misc/*"` adds the folder and indexes it now.
  - `POST /api/v2/knowledge/sources {"workspace": "research", "path": "", "exclude": []}` returns 202 with the job. The running server re-checks every folder every 15 minutes and only processes what changed.
  - `assistant knowledge index` checks for changes right away.
- **What is in the index:** `assistant knowledge status` (or `GET /api/v2/knowledge/status`) shows the documents by status, files that could not be read (for example a scanned PDF: `needs_ocr`), passages versus vectors, open conflicts and running jobs.
- **Search, and why:** `assistant knowledge search who worked with Ana --explain` shows each passage with its keyword rank, meaning rank, word coverage and score. The API equivalent is `POST /api/v2/knowledge/search`.
- **Ask:** `assistant chat docs "..."`, `assistant chat research "..."` or `assistant chat tables "..."`. Answers cite passages as `[S1]` and end with a "Sources:" list. The meta shows `sources`, `grounded`, `invalid_citations` and `not_in_documents`.
- **Which assistant may read what:** `assistant_workspaces` in `config.json`, for example `{"docs": ["research"], "research": ["research"]}`.
- **Disagreements:** `assistant knowledge conflicts` lists them. `--scan` asks the model to compare similar passages (this costs a little), and `--dismiss ID` hides one.
- **A damaged index:** `assistant knowledge check`, then `repair`. For a full start-over, use `rebuild` (vectors only) or `rebuild --from-files` (re-reads everything).
- **Better or worse than last month?** Write your questions to `<data folder>/knowledge/questions.json`, in the format of `docs/retrieval-questions.example.json`, then run `assistant knowledge eval`. It prints the score and the change since the last run. Use `assistant knowledge eval --history` to see every run.

## Multi-step assistants and memory (M7)
Three assistants run as multi-step processes (LangGraph). Each step is saved as it finishes, so a run survives a restart and can be examined, resumed, replayed, branched and compared. See [docs/M7-design.md](docs/M7-design.md).

```powershell
assistant run meeting notes.txt --title "Weekly" --held-on 2026-12-15   # actions, owners, your tasks
assistant run meeting notes.txt                                          # again: "nothing was created twice"
assistant commitments --trends                                           # promises: open, kept, slipping
assistant run presentation "Launch plan" --template talk --brand northwind --text-file data.md
assistant run email message.txt --say "yes to Tuesday"                   # a draft; nothing is sent
assistant runs list | steps ID | resume ID | replay ID | compare A B
assistant runs branch ID --step STEP --change template=workshop
assistant memory list | overview | why ID | correct ID "new text" | forget ID --never-keep
```

- Set `user_name` (and `user_aliases`) first: meeting tasks are created only for your own actions and for actions nobody owns.
- Presentations are saved as one HTML file in `<data>/flows/artifacts/`. Your own brand is a JSON file in `<data>/flows/brands/` (copy the fields of `northwind` from `GET /api/v2/presentations/brands` and `src/assistant/runs/slides.py`).
- API: `/api/v2/runs`, `/api/v2/meetings`, `/api/v2/commitments`, `/api/v2/memory` (list in `src/assistant/api/run_routes.py`). Progress: the live feed with `?topics=runs,commitments,memory`.
- Settings: `run_max_revisions` (self-check rounds, 2), `run_min_branch_success` (0.5), `presentation_brand`, `memory_auto_learn`, `memory_learn_delay_minutes`, `memory_stale_days`, `memory_check_documents`.

## Tests and demo

```powershell
pytest                          # runs offline and never reads your .env or your data
python scripts/demo_m1.py       # M1 walkthrough in a throw-away data folder
python scripts/demo_m2.py       # M2: import, search, history/restore, merge/conflict, trash, retention
python scripts/demo_m3.py       # M3: token, retries, boundary, stale tab, hooks, repeats + clock change, v1/v2, rate limit
python scripts/demo_m4.py       # M4: stop a stream, resumed + rejected uploads, a weekend away (late/merged/dropped), failing job, feed
python scripts/demo_m5.py       # M5: Diego - ambiguity, shared memory, failing provider + fallback, offline, restart, checked model change, cost
python scripts/demo_m6.py       # M6: Hannah - index, versions + conflicts, not-answered, sources, tables, crash + resume, repair, eval
python scripts/demo_m7.py       # M7: Omar - meeting twice, promises kept, restart mid-deck, branch + compare, risky email, memory
```

Tests that need the real seed data run only when `seed_dir` exists. Everywhere else, the small made-up copies in `tests/fixtures/mini-seed/` are used.

## Project documents

`docs/`: a plan and a design note per milestone, plus `gap-log.md`. `docs/SHOWCASE.md`: what was built, how to load the real seed data, and how to present it. `docs/TERMINAL-CHEATSHEET.md`: manual tests per milestone, from the terminal, with the expected output.

**Trying it by hand:** [docs/manual-testing.md](docs/manual-testing.md) has every command, from installing and adding your key to starting the server and checking each milestone (M1–M6).
