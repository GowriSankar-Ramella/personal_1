# Manual testing guide: start the app and check every milestone

Step-by-step commands to install the assistant, start it and check each feature by hand, from M1 (settings) to M5 (models and assistants). The commands are for **Windows PowerShell** (5.1 or 7), run in the project folder.

`pytest` covers all of this automatically and offline. This guide is for seeing the real application work, including real calls to Claude.

**Cost:** everything below costs well under US$0.10 in model calls (default model Claude Sonnet 5.5). Only steps 8 and 9 call the model.

---

## 1. Install

```powershell
cd <your project folder>
git pull
py -3.12 -m venv .venv                 # only the first time (skip if .venv exists)
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install -e .
pytest                                 # expect: all passed, 2 skipped
```

If `Activate.ps1` is blocked, run this once, then activate again:
`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.

## 2. Secrets: the `.env` file

```powershell
assistant new-token                    # prints DA_API_TOKEN=...  (copy this line)
notepad .env                           # create the file if asked
```

Put these lines in `.env` and save:

```
DA_ANTHROPIC_API_KEY=sk-ant-...your key...
DA_API_TOKEN=...the value printed by new-token...
DA_WORKSPACES={"work": "C:/Users/<you>/Documents/assistant-work"}
```

Then create the workspace folder: `mkdir C:\Users\<you>\Documents\assistant-work\inbox`.

`.env` is in `.gitignore`. **Never commit it.** The key is used only for model calls. It is never written to the database, the logs or any API answer.

> **Testing without touching your real data:** run `$env:DA_DATA_DIR = "C:\temp\assistant-test"` in every terminal you use, before the commands below.

---

## 3. M1: settings and folders

```powershell
assistant check          # "Settings are valid"; anthropic_api_key = set; api_token = set; seed data found: True
assistant where          # where the data, logs and run records are
assistant config-set log_level DEBUG
assistant config-set log_level INFO
```

## 4. M2: the data

```powershell
assistant db upgrade     # creates/updates the database (a backup is made first)
assistant db status      # shows the latest revision: 0007_runs_and_memory
assistant seed-import    # "Imported: ..."; a few "skipped" rows are expected (bad data in the seed)
assistant search report  # hits in tasks, notes and messages
assistant retention      # the data-keeping rules, and what would be removed now
```

Running `seed-import` again adds nothing: it never creates duplicates.

---

## 5. Start the server (terminal 1)

```powershell
.\.venv\Scripts\Activate.ps1
assistant serve          # leave this running; API docs: http://127.0.0.1:8765/docs
```

## 6. Prepare terminal 2

Open a second PowerShell in the project folder, then run:

```powershell
.\.venv\Scripts\Activate.ps1
$base = "http://127.0.0.1:8765"
$tok  = "PASTE-YOUR-DA_API_TOKEN-HERE"
$h    = @{ Authorization = "Bearer $tok" }
```

> Windows PowerShell 5.1 sometimes shows accented letters wrongly (e.g. `â`) and hides text in `<...>` in error messages. That is the terminal, not the data. `curl.exe` shows the exact answer.

---

## 7. M3: the local API

```powershell
Invoke-RestMethod "$base/health"                                          # status ok
try { Invoke-RestMethod "$base/api/v2/tasks" } catch { $_.Exception.Response.StatusCode.value__ }   # 401: no token
(Invoke-RestMethod "$base/api/v2/tasks" -Headers $h).items | Format-Table id,title,status
```

**Create a task, change it, then see a conflict.** Changes need `If-Match` with the version you read. Changing the *same* field from an old version is a conflict (a "stale tab"). A change to a *different* field from an old version is merged instead.

```powershell
$t = Invoke-RestMethod "$base/api/v2/tasks" -Method Post -Headers $h -ContentType "application/json" -Body '{"title":"Call Ana"}'
Invoke-RestMethod "$base/api/v2/tasks/$($t.id)" -Method Patch -Headers ($h + @{"If-Match"="1"}) -ContentType "application/json" -Body '{"title":"Call Ana today"}'
try { Invoke-RestMethod "$base/api/v2/tasks/$($t.id)" -Method Patch -Headers ($h + @{"If-Match"="1"}) -ContentType "application/json" -Body '{"title":"Call Ana tomorrow"}' } catch { $_.ErrorDetails.Message }   # conflict
```

**Files: only inside the workspace.**

```powershell
Invoke-RestMethod "$base/api/v2/files/work/content?path=notes/hello.txt" -Method Put -Headers $h -ContentType "application/json" -Body '{"text":"hello"}'
(Invoke-RestMethod "$base/api/v2/files/work/content?path=notes/hello.txt" -Headers $h).text                 # hello
try { Invoke-RestMethod "$base/api/v2/files/work/content?path=../secret.txt" -Headers $h } catch { $_.ErrorDetails.Message }   # path_not_available
```

**Search and calendar.**

```powershell
Invoke-RestMethod "$base/api/v2/search?q=report" -Headers $h | Format-Table kind,title
Invoke-RestMethod "$base/api/v2/calendar?start=2026-03-01T00:00:00Z&end=2026-04-01T00:00:00Z" -Headers $h
```

---

## 8. M4: background work

**The queue, and a long job.** Starting an import answers `202` at once; the worker does the work.

```powershell
Invoke-RestMethod "$base/api/v2/queue" -Headers $h
$j = Invoke-RestMethod "$base/api/v2/imports" -Method Post -Headers $h -ContentType "application/json" -Body '{"source":"seed"}'
Start-Sleep 3; Invoke-RestMethod "$base/api/v2/jobs/$($j.id)" -Headers $h                     # status done
```

**A reminder one minute from now.**

```powershell
$start = (Get-Date).AddMinutes(1).ToString("yyyy-MM-ddTHH:mm:00")
Invoke-RestMethod "$base/api/v2/schedules" -Method Post -Headers $h -ContentType "application/json" -Body (@{kind="reminder"; name="Stretch"; start=$start; text="Stand up and stretch"} | ConvertTo-Json)
Invoke-RestMethod "$base/api/v2/schedules" -Headers $h | Format-Table name,kind,system,next_run   # yours + 2 built-in
```

**Upload: start, send the bytes, then a check stores the file.**

```powershell
$bytes = [Text.Encoding]::UTF8.GetBytes("hello upload`n")
$up = Invoke-RestMethod "$base/api/v2/uploads" -Method Post -Headers $h -ContentType "application/json" -Body (@{workspace="work"; folder="inbox"; filename="hello.txt"; size=$bytes.Length} | ConvertTo-Json)
Invoke-RestMethod "$base/api/v2/uploads/$($up.id)" -Method Put -Headers ($h + @{"Upload-Offset"="0"}) -ContentType "application/octet-stream" -Body $bytes
Start-Sleep 2; Invoke-RestMethod "$base/api/v2/uploads/$($up.id)" -Headers $h                  # status stored
```

**A streamed answer, word by word** (press Ctrl+C to stop it early):

```powershell
curl.exe -N -H "Authorization: Bearer $tok" "$base/api/v2/briefing/stream?pace_ms=100"
```

**The job list.**

```powershell
(Invoke-RestMethod "$base/api/v2/jobs" -Headers $h).items | Format-Table id,kind,status,reason
assistant jobs                                                                             # the same, from the command line
```

**The live feed (terminal 3).** This shows the reminder arriving. Save this as `watch_feed.py` anywhere *outside* the project:

```python
import asyncio, sys, websockets

async def main(token):
    url = "ws://127.0.0.1:8765/api/v2/feed?topics=jobs,reminders,uploads"
    async with websockets.connect(url, additional_headers={"Authorization": f"Bearer {token}"}) as ws:
        print("connected")
        async for message in ws:
            print(message)

asyncio.run(main(sys.argv[1]))
```

```powershell
.\.venv\Scripts\Activate.ps1
python <path>\watch_feed.py <your DA_API_TOKEN>
```

At the minute you scheduled, you should see: reminder `queued` → `running` → `{"topic":"reminders", ... "Stand up and stretch"}` → `done`.

---

## 9. M5: models and assistants (real calls to Claude)

**A first call without the server:**

```powershell
assistant model                                       # the 3 Claude models, prices, "usable: yes"
assistant chat general "Say hello in one short sentence"
```

**Back in terminal 2, add a helper:**

```powershell
function Ask($name, $text, $conv = $null) {
  $body = @{ message = $text; conversation_id = $conv } | ConvertTo-Json
  $r = Invoke-RestMethod "$base/api/v2/assistants/$name/chat" -Method Post -Headers $h -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($body))
  $script:conv = $r.conversation_id
  ""
  $r.reply
  "  -> model: $($r.model) | why: $($r.reason) | cost: `$$($r.cost_usd) | changed: $(($r.actions | ForEach-Object { $_.action }) -join ', ')"
}
```

**Providers and models.**

```powershell
(Invoke-RestMethod "$base/api/v2/llm/providers" -Headers $h) | Format-Table name,configured,models   # configured True; never the key
(Invoke-RestMethod "$base/api/v2/llm/models" -Headers $h) | Format-Table id,tier_name,input_per_mtok,output_per_mtok,usable
Invoke-RestMethod "$base/api/v2/llm/default" -Headers $h
(Invoke-RestMethod "$base/api/v2/assistants" -Headers $h) | ForEach-Object { "$($_.name): $($_.model.model) - $($_.model.reason)" }
```

**Changing the default model is checked.**

```powershell
try { Invoke-RestMethod "$base/api/v2/llm/default" -Method Put -Headers $h -ContentType "application/json" -Body '{"model":"claude-opus-5-5"}' } catch { $_.ErrorDetails.Message }   # 409 confirmation_needed
try { Invoke-RestMethod "$base/api/v2/llm/default" -Method Put -Headers $h -ContentType "application/json" -Body '{"model":"gpt-x"}' } catch { $_.ErrorDetails.Message }             # 422 model_unavailable
```

**The four assistants.**

```powershell
Ask general  "In one sentence: what is SQLite?"
Ask tasks    "Add a task: call the plumber tomorrow at 10am"
Ask tasks    "What tasks are open?" $conv
Ask tasks    "Mark the report as done"
Ask personal "Remember: never schedule meetings on Fridays"
Ask calendar "Book a 30 minute call with Ana this Friday at 3pm"
Ask calendar "What's on my calendar this week?"
```

What to look for:
- "Add a task" shows `changed: task.created`.
- "What tasks are open?" continues the same conversation, because it is sent with `$conv`.
- "Mark the report as done" should ask *which* report and change nothing: several items match "report".
- The Friday booking should point out the remembered rule.

**A streamed chat answer.** You should see `start`, `conversation`, many `chunk` events, `done`, then `end`. Press Ctrl+C during a second run: the partial answer is saved, marked as stopped.

```powershell
'{"message":"Give me three tips for a productive morning"}' | Out-File -Encoding ascii chat.json
curl.exe -N -X POST -H "Authorization: Bearer $tok" -H "Content-Type: application/json" --data-binary "@chat.json" "$base/api/v2/assistants/general/chat/stream"
```

**Conversations, the record of every call, and cost.**

```powershell
(Invoke-RestMethod "$base/api/v2/conversations" -Headers $h).items | Format-Table id,title,assistant
Invoke-RestMethod "$base/api/v2/conversations/$conv/messages" -Headers $h | Format-Table role,content -Wrap
(Invoke-RestMethod "$base/api/v2/llm/calls?limit=10" -Headers $h).items | Format-Table model,status,input_tokens,output_tokens,cost_usd,reason
Invoke-RestMethod "$base/api/v2/llm/usage" -Headers $h | ConvertTo-Json -Depth 4
```

**Automatic fallback.** Disable Sonnet, ask a question, then turn Sonnet back on. The answer should come from `claude-haiku-5-5`, with why: `fallback model #1`.

```powershell
Invoke-RestMethod "$base/api/v2/llm/models/claude-sonnet-5-5" -Method Patch -Headers $h -ContentType "application/json" -Body '{"enabled":false}'
Ask general "Say hi"
Invoke-RestMethod "$base/api/v2/llm/models/claude-sonnet-5-5" -Method Patch -Headers $h -ContentType "application/json" -Body '{"enabled":true}'
```

**Offline.** Turn Wi-Fi off, then run the two commands below. Turn Wi-Fi back on afterwards.
- `Ask` fails after a few retries with `llm_unavailable` and an "offline" hint.
- Reading the conversations still works.

```powershell
Ask general "hi"
(Invoke-RestMethod "$base/api/v2/conversations" -Headers $h).items | Format-Table id,title
```

**Command line.** Run these in another terminal, or after stopping the server:

```powershell
assistant usage            # total cost, by model, assistant and day
assistant eval             # 6 checks against the real model: pass rate and cost
```

---

## 9b. M6: your documents

**Set up a workspace.** Pick a folder with a few documents (pdf, docx, md, txt, csv, xlsx), for example `C:\Users\you\Documents\research`. Add it to `config.json` in the data folder (`assistant where` shows the path), and say which assistants may read it:

```json
{"workspaces": {"research": "C:/Users/you/Documents/research"},
 "assistant_workspaces": {"docs": ["research"], "research": ["research"], "tables": ["research"]}}
```

> Use the command line while the server is **stopped**, or the API while it is **running**, not both at once. Chroma's local store is meant for one process at a time.

**Command line** (server stopped):

```powershell
assistant knowledge setup-model                 # optional, once: local MiniLM model (about 80 MB)
assistant knowledge add research --exclude "private/*"
assistant knowledge status                      # documents, what could not be read (e.g. scanned PDFs), conflicts
assistant knowledge search who worked on the project --explain
assistant chat docs "Summarise what my documents say about X"      # real model call; answer ends with Sources:
assistant chat tables "Which person logged the most hours?"
assistant knowledge check
assistant knowledge eval --questions docs\retrieval-questions.example.json   # replace with your own questions
```

**API** (server running, terminal 2):

```powershell
$src = Invoke-RestMethod "$base/api/v2/knowledge/sources" -Method Post -Headers $h -ContentType "application/json" -Body '{"workspace":"research"}'
Invoke-RestMethod "$base/api/v2/jobs/$($src.job.id)" -Headers $h            # done after a moment
Invoke-RestMethod "$base/api/v2/knowledge/status" -Headers $h
(Invoke-RestMethod "$base/api/v2/knowledge/search" -Method Post -Headers $h -ContentType "application/json" -Body '{"query":"who worked with whom"}').hits | Format-Table path,location,score
Ask docs "What do my documents say about ...?"
```

**Things to try:** rename a file, edit one and delete one, then `assistant knowledge index`. The result shows `moved`, `indexed` and `removed`. Ask about something that isn't in the documents: the answer says so. Add a folder outside the workspace: refused.

---

## 9c. M7: meetings, presentations, emails, memory (real calls to Claude)

**Tell it who you are** (meeting tasks are created only for your own actions and for actions nobody owns):

```powershell
assistant config-set user_name "Omar Haddad"
assistant where                          # the line "config file : C:\...\config.json"
notepad C:\...\config.json               # that path
```

In `config.json`, add `"user_aliases": ["Omar"]`. Lists and dictionaries are easiest to edit there: Windows PowerShell 5.1 removes the inner quotes from `'["Omar"]'` before `config-set` sees them.

**A meeting.** Save a transcript as `notes.txt` with lines like `Lena: I'll send the budget by Friday.` (a time like `[09:01]` in front is fine).

```powershell
assistant run meeting notes.txt --title "Weekly" --held-on 2026-12-15   # owners, sources, your tasks
assistant run meeting notes.txt --title "Weekly" --held-on 2026-12-15   # again: "nothing was created twice"
assistant commitments                    # open promises, who made them, the line they said it in
assistant commitments --trends           # recurring topics, promises kept, slipping work
assistant runs steps RUN_ID              # every saved step and what it changed
```

**A presentation**, then a branch in another template, compared:

```powershell
"Sign-ups: Sep 120, Oct 180, Nov 260" | Set-Content data.md
assistant run presentation "Launch plan" --template talk --brand northwind --text-file data.md
assistant runs show RUN_ID               # prints "N slides -> C:\...\flows\artifacts\RUN_ID.html"
start C:\...\flows\artifacts\RUN_ID.html  # opens in the browser; arrow keys move, "n" shows speaker notes
assistant runs steps RUN_ID              # copy the step whose "next" is outline
assistant runs branch RUN_ID --step STEP_ID --change template=workshop
assistant runs compare RUN_ID BRANCH_ID
```

**Restart in the middle** (server running): start a presentation with the API, stop the server (Ctrl+C) while the feed shows `wrote slide 2`, start it again. After the job's lease runs out (`job_lease_seconds`), the run continues; `runs steps` shows the earlier slides were not written again.

```powershell
$r = Invoke-RestMethod "$base/api/v2/runs/presentation" -Method Post -Headers $h -ContentType "application/json" -Body '{"input":{"topic":"Launch plan","slides":10}}'
Invoke-RestMethod "$base/api/v2/runs/$($r.run.id)" -Headers $h
```

**An email.** Save an email (with `From:` and `Subject:` lines) as `mail.txt`, put a made-up password or card number `4111 1111 1111 1111` in it.

```powershell
assistant run email mail.txt --say "yes to Tuesday"     # flags, a draft; "Nothing was sent"
assistant runs steps RUN_ID                             # the "screen" step's state shows [CARD-1], not the number
```

**Memory.**

```powershell
assistant chat personal "Remember that I live in Lisbon"
assistant memory add Lives in Porto --key home_city      # a new answer replaces the old one
assistant memory list --all
assistant memory why MEMORY_ID                          # sources, quotes, confidence, conflicts
assistant memory forget MEMORY_ID --never-keep
assistant memory overview
assistant memory maintain                               # merge, expire, stale, conflicts, documents (if indexed)
```

Memories are also learned in the background from your own chat messages, 10 minutes after a conversation goes quiet (server running).

---

## 10. Demos without a server

Each demo uses its own throw-away data folder and fake data. M5's demo uses fake models (no key, no cost).

```powershell
python scripts/demo_m1.py
python scripts/demo_m2.py
python scripts/demo_m3.py
python scripts/demo_m4.py
python scripts/demo_m5.py
python scripts/demo_m6.py
python scripts/demo_m7.py
```

## 11. Stopping

Press Ctrl+C in terminal 1. Waiting jobs stay queued and run on the next start.

---

## Troubleshooting

| You see | Meaning and fix |
|---|---|
| `401 unauthorized` | `$tok` doesn't match `DA_API_TOKEN` in `.env`. |
| `llm_not_configured` | No `DA_ANTHROPIC_API_KEY` in `.env`, or the server started before you added it. Restart `assistant serve`. |
| `llm_unavailable` | Every model failed. The message lists each model tried and why: `auth` = wrong key, `credit_exhausted` = no credit, `connection` = offline. |
| `confirmation_needed` | The model is stronger or more expensive. Resend with `"confirm": true`. |
| `path_not_available` | The path is outside the workspaces in `DA_WORKSPACES`. |
| `Invalid host header` | Use `127.0.0.1` or `localhost`, not the machine's name or IP address. |
| `seed data found: False` | `seed_dir` doesn't exist on this machine. Set `DA_SEED_DIR=<path to seed-data>` in `.env`. |
| `pytest` fails in `test_seed_import_loads_untidy_data_and_reports_bad_rows` | The test data in `tests/fixtures/mini-seed` is missing or changed locally. Run `git status`, then `git checkout -- tests/fixtures/mini-seed`, then run `pytest` again. |
| `ImportError` / circular import | A source file was changed locally. Run `git status`, then `git checkout -- <file>`, then `pip install -e .`. |
| Something else | Note the `run_id` in the error. `assistant where` shows the runs folder, which has a file named after that id. |
