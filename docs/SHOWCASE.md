# Showcase guide: what was built, how to show it, how to load the real seed data

All commands are for **Windows PowerShell**, run in the project folder with the virtual environment active (`.\.venv\Scripts\Activate.ps1`).

---

## 1. What this application is, in one minute

A **local desktop assistant backend**. It keeps the user's tasks, notes, calendar, conversations and documents in one SQLite file on their own computer, and offers:

- a **command line** (`assistant ...`);
- a **local web API** (`assistant serve`, only reachable from this computer, protected by a token);
- **AI assistants** (Claude) that work on that data through the same rules as the API.

**The one rule behind everything:** nothing leaves the machine except calls to the language model. There are tests that prove it (section 6).

```
  CLI (assistant ...)        Local API (FastAPI, /docs)        Live feed (WebSocket)
          \                         |                               /
           +------------------ services (rules) -------------------+
           |   M2 store: SQLite + history + trash + search          |
           |   M3 boundary: only allowed folders                    |
           |   M4 jobs: queue, worker, scheduler, uploads           |
           |   M5 gateway: Claude, retries, fallback, cost          |
           |   M6 knowledge: documents -> passages -> Chroma        |
           |   M7 runs (LangGraph) + long-term memory               |
           +--------------------------------------------------------+
```

| Milestone | What it gives the user | Where it lives |
|---|---|---|
| **M1** Foundation | Layered settings (defaults < config.json < .env < env vars < `--set`), live reload, logs with secrets removed, one record file per run | `config.py`, `observability.py`, `redaction.py` |
| **M2** Data | One SQLite file; every change versioned (history, restore); trash; full-text search; two edits at once merged or refused, never silently lost; retention rules; seed import; database upgrades with backups | `store.py`, `repository.py`, `seed_import.py`, `migrations/` |
| **M3** Local API | Token-protected API on 127.0.0.1; ETag/If-Match; idempotency keys; file access only inside "workspaces"; repeating events across clock changes; hooks; v1/v2 | `api/`, `boundary.py`, `recurrence.py` |
| **M4** Background work | Job queue that survives restarts; retries; cancel; schedules (reminders, daily briefing) and what happens when the PC was off; resumable uploads; a live progress feed; streaming | `jobs.py`, `worker.py`, `scheduler.py`, `uploads.py`, `feed.py` |
| **M5** Models & assistants | Claude through one gateway: retries, fallback model, cost per call, checked model changes; assistants (general, personal, calendar, tasks) with tools; conversations that survive restarts; prompt eval | `llm/`, `agents/` |
| **M6** Documents | Index a folder (pdf, docx, md, txt, csv, xlsx); keyword + meaning search with explanations; answers with sources; "the documents don't say"; conflicts between documents shown; check/repair; retrieval score | `knowledge/` |
| **M7** Multi-step assistants & memory | Meeting notes → owners, tasks, commitments, trends; presentation → one HTML file in a brand; email → safe draft, never sent; runs that survive restarts, replay, branch, compare; memory with sources, confidence, "why do you believe this?", forget-for-good | `runs/`, `memory.py` |

Each milestone has a plan and a design note in `docs/`, and `docs/gap-log.md` lists every decision where the brief was unclear (82 rows).

---

## 2. Set up on the machine that has the seed data

```powershell
cd C:\Users\gramella\HU_Projects\hu-python-genai-final-assignment-gramella_deloit-1797337485332
git pull
py -3.12 -m venv .venv                      # first time only
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt             # M7 added langgraph-checkpoint-sqlite
pip install -e .
assistant new-token                         # copy the printed DA_API_TOKEN=... line
notepad .env
```

`.env` (never committed):

```
DA_ANTHROPIC_API_KEY=sk-ant-...your key...
DA_API_TOKEN=...the value from new-token...
```

**Use a separate data folder for the showcase**, so you can delete it and start clean at any time. Put this line in `.env` too:

```
DA_DATA_DIR=C:\da-showcase
```

Then:

```powershell
assistant check            # "Settings are valid", api key = set, seed data found: True
assistant where            # where the database, config.json, logs and run records are
```

`seed data found: True` means the default `seed_dir` (`C:\Users\gramella\Downloads\assignment\assignment\seed-data`) exists. If the seed is somewhere else, add `DA_SEED_DIR=C:\path\to\seed-data` to `.env`.

---

## 3. Loading the real seed data

The seed has two kinds of content, and they go in two different ways.

### 3a. Records (notes, tasks, calendar, conversations) → `seed-import`

The importer reads these files from the seed folder:

| File | Becomes |
|---|---|
| `notes/notes.json` | notes (and projects named in them) |
| `tasks/tasks.json` | tasks |
| `calendar/events.json` | events (time zones kept, repeating rules) |
| `conversations/*.json` | conversations and their messages |

```powershell
assistant db upgrade        # creates the database (structure 0007_runs_and_memory)
assistant seed-import       # prints what was imported and which bad rows were skipped, with the reason
assistant seed-import       # run it again: nothing new (no duplicates). Good to show.
assistant search beacon     # full-text search across what was imported
```

A few "skipped" lines are expected: the seed is deliberately untidy. Each skipped line says the file, the row and why.

With the server running, the same import is a background job: `POST /api/v2/imports {"source": "seed"}`, which can be cancelled and resumed.

### 3b. Files (documents) → a workspace, then index them

First look at what the seed folder contains:

```powershell
$seed = "C:\Users\gramella\Downloads\assignment\assignment\seed-data"
dir $seed
dir $seed\files            # the M3 tests imitate files\workspace, workspace-old, accountant, journal
```

**Copy the files you want to use**, so the original seed stays untouched (the API can write files inside a workspace):

```powershell
Copy-Item -Recurse "$seed\files\workspace" C:\da-showcase-files\workspace
```

Open `config.json` (`assistant where` shows the path) with `notepad` and add the workspace and your name. Use forward slashes:

```json
{
  "workspaces": {"workspace": "C:/da-showcase-files/workspace"},
  "user_name": "Omar Haddad",
  "user_aliases": ["Omar"]
}
```

Only `workspace` is listed. The private neighbours (`accountant`, `journal`) are not workspaces, so the assistant can never read them. That is the M3 boundary.

Then index the documents (M6):

```powershell
assistant knowledge setup-model               # optional, once: local MiniLM model (~80 MB) for better search
assistant knowledge add workspace             # indexes every readable document in it
assistant knowledge status                    # what was indexed, what could not be read (e.g. scanned PDF)
assistant knowledge search budget --explain   # passages + why each ranked where it did
assistant chat docs "What do my documents say about the Beacon report?"   # answer ends with Sources:
```

### 3c. Meeting transcripts and emails (M7)

If the seed has meeting notes or emails (look in `dir $seed -Recurse -Include *.txt,*.md,*.eml`), run them directly:

```powershell
assistant run meeting "$seed\path\to\meeting.txt" --title "Weekly" --held-on 2026-12-15
assistant run email "$seed\path\to\message.txt" --say "yes, Tuesday works"
```

A transcript must have lines like `Name: what they said` (a `[09:01]` in front is fine). If there are none in the seed, write a short one yourself, or use the one in `tests/run_fixtures.py` (copy the `TRANSCRIPT` text into `notes.txt`).

> **Cost:** these call Claude. A meeting or email costs a few cents; a presentation a little more. `assistant usage` shows the total.

---

## 4. The interview: a 20-minute plan

Show it in this order: **proof first, story second, live last.**

### Step 1: it works and is tested (2 min)

```powershell
pytest                    # ~330 tests, offline, about 2 minutes. Start it first, talk while it runs.
```

"The tests never touch the network or my real data. Every test gets its own temporary folder. Models are scripted fakes, so they are repeatable and free."

### Step 2: the scenario demos (8 min)

Each demo tells the story from the brief, in a throw-away folder, with fake models (no key, no cost, the same every time). Pick two or three; M5–M7 are the most impressive.

```powershell
python scripts/demo_m2.py   # import twice, search, history + restore, two edits at once, trash, retention
python scripts/demo_m3.py   # token, retries, boundary, stale browser tab, hooks, clock change, v1/v2
python scripts/demo_m4.py   # stop a stream, resumed upload, PC off for a weekend, failing job, live feed
python scripts/demo_m5.py   # Diego: ambiguous request, shared memory, provider failing + fallback, cost
python scripts/demo_m6.py   # Hannah: index, versions + conflicts, "not in the documents", tables, repair
python scripts/demo_m7.py   # Omar: meeting twice, promises, restart mid-deck, branch+compare, risky email, memory
```

What to point at in `demo_m7.py`:

| Section | Say |
|---|---|
| 1 | "Owner changed half-way: recorded with the line. 'I'll sort that' kept as *no date*. Unowned work became 'Find out who will…'." |
| 2 | "Run it again: same run returned. Forced re-analysis: zero new tasks." |
| 3 | "Next meeting says the budget is done → closed automatically. A month later, the undated promises are reported as slipping." |
| 4 | "The model service fails on one slide; the 'process' restarts; only that slide is redone. The outline is not redone." |
| 5 | "Branch the same run into another template and compare side by side; a variant with a cheaper model costs less." |
| 6 | "The password never reached the model. The scam is flagged five ways; the reply refuses. Nothing was sent." |
| 7 | "Every memory has a source and confidence. 'Why do you believe this?' Conflicts are shown, not resolved silently. Never-keep removes it for good." |

### Step 3: the real application, live (8 min)

Terminal 1:

```powershell
assistant serve           # http://127.0.0.1:8765/docs
```

Open **http://127.0.0.1:8765/docs** in a browser, press **Authorize**, paste the token. Swagger lists every endpoint, grouped by milestone. Things to click:

1. `GET /api/v2/tasks`: the imported seed tasks (no token → 401: show that too).
2. `GET /api/v2/search?q=...`: search.
3. `GET /api/v2/llm/models`: the model catalog and why a model can or can't be used.
4. `POST /api/v2/assistants/tasks/chat` with `{"message": "what is due this week?"}`: a real Claude answer, with `model`, `reason`, `cost_usd` and `actions`.
5. `POST /api/v2/runs/meeting` with a transcript, then `GET /api/v2/runs/{id}` and `GET /api/v2/runs/{id}/steps`.
6. `GET /api/v2/runs/{id}/artifact` for a presentation: the HTML deck (arrow keys, "n" for notes).
7. `GET /api/v2/memory/overview`: what the assistant knows about the user.

Terminal 2 (command line while the server runs is fine for everything except `knowledge`, see Troubleshooting):

```powershell
assistant jobs                         # background jobs and their reasons
assistant usage                        # what the model calls cost
assistant runs list
assistant commitments --trends
assistant memory list
```

### Step 4: show the engineering (2 min)

- `docs/gap-log.md`: "the brief was unclear here; this is what I decided and why."
- One design note, e.g. `docs/M7-design.md`: the diagram and the failure table.
- `git log --oneline`: small commits, one tag per milestone (`git tag`).
- `assistant where` → open a `runs\...jsonl` file: every request/job/run is recorded, with secrets removed.

---

## 5. Command cheat sheet, by milestone

```powershell
# M1  settings, logs
assistant check ; assistant where
assistant config-set log_level DEBUG          # lists/dicts: edit config.json in notepad
assistant --set log_level=DEBUG check         # one command only

# M2  data
assistant db status ; assistant db upgrade
assistant seed-import ; assistant search WORDS --kind tasks
assistant retention ; assistant retention --days-ahead 7

# M3  API (server)
assistant new-token ; assistant serve         # then http://127.0.0.1:8765/docs

# M4  background work
assistant jobs ; assistant jobs --status dead ; assistant jobs retry ID ; assistant jobs cancel ID

# M5  models and assistants (real calls)
assistant model ; assistant model use claude-haiku-5-5 --yes
assistant chat tasks "what is due this week?" ; assistant chat personal "remember I prefer short emails"
assistant usage --days 7 ; assistant eval

# M6  documents
assistant knowledge add WORKSPACE ; assistant knowledge status ; assistant knowledge index
assistant knowledge search WORDS --explain ; assistant knowledge conflicts
assistant knowledge check ; assistant knowledge repair ; assistant knowledge eval
assistant chat docs "..." ; assistant chat research "..." ; assistant chat tables "..."

# M7  runs, commitments, memory (real calls)
assistant run meeting notes.txt --title "Weekly" --held-on 2026-12-15
assistant run presentation "Launch plan" --template talk --brand northwind --text-file data.md
assistant run email mail.txt --say "yes to Tuesday"
assistant runs list | show ID | steps ID | resume ID | cancel ID | compare A B
assistant runs replay ID ; assistant runs branch ID --step STEP --change template=workshop
assistant commitments ; assistant commitments --trends ; assistant commitments --close ID
assistant memory list | overview | why ID | add TEXT --key KEY | correct ID "text" | confirm ID
assistant memory forget ID --never-keep ; assistant memory maintain
```

Everything is also in `README.md`; `docs/TERMINAL-CHEATSHEET.md` has terminal-only manual tests with expected output, and `docs/manual-testing.md` walks through the API step by step.

---

## 6. Questions an interviewer is likely to ask

| Question | Short answer, and where to show it |
|---|---|
| How do you know nothing leaves the machine? | API on 127.0.0.1 with Host checks; local embeddings; Chroma telemetry off. Tests block all sockets: `pytest -k "network"` (`test_indexing_and_search_never_use_the_network`, `test_runs_never_use_the_network_apart_from_the_model`). |
| Where are secrets? | Only in `.env` (git-ignored). Logs, run records, API answers and model-call records are redacted; a test checks no API response contains the key. |
| What if two clients edit the same task? | Versions + If-Match: different fields merge, the same field gives 409. Nothing is silently overwritten (M2/M3). |
| What if the app crashes mid-job? | Jobs have leases; an expired lease is picked up again; imports, indexing and runs continue from where they stopped (M4, M6, M7). |
| What if Claude is down? | Retries with growing waits, then the fallback model; a clear 503 listing every attempt. Multi-step runs wait and resume (M5, M7). |
| How do you stop the model making things up? | Sources required: citations are checked against what was shown (M6); meeting actions must point at real transcript lines; learned memories must quote the user (M7). |
| Why LangGraph? | Saved state after every step (checkpoints), parallel branches (`Send`), conditional loops for self-checks, and "time travel" for replay and branch. |
| Why SQLite + Chroma? | SQLite is the truth (one file, transactions, full-text search); Chroma only holds vectors and can be rebuilt from SQLite. |
| What would you do next? | M8 safety/approvals (confirm before deleting through chat), OCR for scanned PDFs, a real email/calendar connection with the same "prepare, don't act" rule. |

---

## 7. Troubleshooting

| Problem | Fix |
|---|---|
| `Activate.ps1` blocked | `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` |
| `seed data found: False` | Set `DA_SEED_DIR=...` in `.env` |
| `llm_not_configured` / "No API key" | `DA_ANTHROPIC_API_KEY` in `.env`, in the folder you run from |
| `knowledge` commands while the server runs | Stop the server first, or use the API. Chroma's local store is for one process at a time. |
| `config-set` with a list/dict fails in PowerShell | Edit `config.json` in notepad (`assistant where` shows it). PowerShell 5.1 removes the inner quotes. |
| Start completely clean | Stop the server, delete `C:\da-showcase` (and `C:\da-showcase-files`), run `assistant seed-import` again |
| Accented letters look wrong | It's the PowerShell 5.1 console, not the data; `curl.exe` or Swagger shows it correctly |
