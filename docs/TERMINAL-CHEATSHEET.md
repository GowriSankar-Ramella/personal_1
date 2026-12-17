# Terminal cheat sheet: show that the assistant works, milestone by milestone

Every command below runs in **one PowerShell window**, in the project folder, with the virtual environment active. No browser and no server are needed (section 9 adds the server if you want it). The "You'll see" lines are real outputs, shortened.

Commands marked **[Claude]** call the real model and cost a few cents. Everything else is free and works offline.

---

## 0. Before the interview (5 minutes, once)

```powershell
cd <project folder>
.\.venv\Scripts\Activate.ps1
assistant check                 # "Settings are valid."  anthropic_api_key = set
```

**Use a clean showcase data folder.** Put `DA_DATA_DIR=C:\da-showcase` in `.env`, then:

```powershell
Remove-Item -Recurse -Force C:\da-showcase -ErrorAction SilentlyContinue   # start from nothing
assistant where
```

**Prepare an empty document folder and a transcript.** The documents for M6 are created in section 6. Don't copy seed files into this folder: the seed's `.json` files are not documents (the M6 index reads txt, md, pdf, docx, csv and xlsx), and its records are loaded by `seed-import` instead.

```powershell
mkdir C:\da-showcase-files\work -Force | Out-Null
@"
[09:00] Omar Haddad: Budget first, then the launch.
[09:01] Lena Fischer: I'll send the revised budget to finance by Friday.
[09:02] Lena: Sure, I'll look at the vendor contract.
[09:04] Omar: I'll sort the launch checklist.
[09:05] Lena: Actually Raj will take over the vendor contract, he knows them.
[09:05] Raj Mehta: Fine, I'll handle the vendor contract by next Wednesday.
[09:06] Omar: Someone needs to book the interview rooms.
"@ | Set-Content C:\da-showcase-files\notes.txt
```

**Settings for the workspace and for "who am I"**: open the config file shown by `assistant where` in Notepad (say *Yes* if it asks to create it) and paste:

```json
{"workspaces": {"work": "C:/da-showcase-files/work"},
 "user_name": "Omar Haddad", "user_aliases": ["Omar"]}
```

---

## 1. Proof first: the automated tests (start it, talk while it runs)

```powershell
pytest                                   # ~330 passed, 2 skipped, about 2 minutes, offline
pytest -k network                        # the "nothing leaves the machine" tests
```

**Say:** "Every test runs in a throw-away folder with fake models. The tests never touch my data or the network."

---

## 2. M1: settings, logs, run records

```powershell
assistant check
assistant where
assistant --set log_level=DEBUG check    # a one-command override
assistant config-set log_level DEBUG     # saved in config.json, picked up live
assistant config-set log_level INFO
```

**You'll see:** `Settings are valid.`, every setting with `(live)` or `(restart)`, and `anthropic_api_key = set` (never the key itself).

**Proves:** layered settings (defaults < config.json < .env < env vars < `--set`), live reload, secrets never printed.

Show a run record (secrets removed):

```powershell
Get-ChildItem C:\da-showcase\runs -Recurse -File | Select-Object -Last 1 | Get-Content | Select-Object -First 3
```

---

## 3. M2: data, import without duplicates, search, retention

```powershell
assistant db status                      # structure: (empty)  (latest: 0007_runs_and_memory)
assistant seed-import                    # creates the database (backup first), then imports
assistant seed-import                    # again
assistant search report
assistant search report --kind tasks
assistant retention
```

**You'll see:**

```
Imported: 2 projects, 3 notes, 3 tasks, 3 events, 1 conversations, 2 messages
  skipped notes.json #4: String should have at least 1 character
  skipped events.json #4: Value error, event end must be after its start
Imported: nothing new
[tasks] Send Beacon interim report to Helio  id=seed-t-001
[messages] (untitled)  …Alpha steering at 3 pm and the Beacon [report] is due Friday.
```

(The counts above are from the small test seed; the real seed gives bigger numbers.)

**Proves:**
- Untidy data is skipped with the reason, never a crash.
- Running the import twice adds nothing.
- Full-text search covers tasks, notes and messages.
- Retention rules are stated in plain words.

---

## 4. M3/M4: background jobs (from the terminal)

```powershell
assistant jobs                           # every background job with its reason
assistant jobs --status dead             # jobs that gave up, and why
```

**You'll see** (after section 6 below): `#1 knowledge.index done ... folder added`, and later `run.execute dead ... gave up: MissingApiKeyError ...` if a run failed.

**Say:** "Slow work becomes a job: it survives restarts, retries with growing waits, can be cancelled, and always says why it is in its state."

For the API, hooks, uploads and the live feed, use section 9 or `python scripts/demo_m3.py` / `demo_m4.py`.

---

## 5. M5: models, assistants, cost

```powershell
assistant model                          # catalog, prices, which models are usable and why not
assistant chat general "Say hello in one short sentence"                         # [Claude]
assistant chat tasks "Add a task: call the plumber tomorrow at 10am"             # [Claude]
assistant chat tasks "Mark the report as done"                                   # [Claude]
assistant chat personal "Remember: never schedule meetings on Fridays"           # [Claude]
assistant chat calendar "Book a call with Ana this Friday at 3pm"                # [Claude]
assistant usage                          # total cost, by model / assistant / day
```

**You'll see:** each answer ends with `[claude-sonnet-5-5: the default model; $0.00xx; conversation ...]` and `changed: {...}` for what it did.
- "Mark the report as done" asks *which* report (several match) and changes nothing.
- The Friday booking mentions the remembered rule.

**Show the clear error without a key** (rename `.env` for a moment, or use a terminal without it):

```
No Anthropic API key found, so no model can be called. Add DA_ANTHROPIC_API_KEY=<your key> to the .env file ...
```

**Model change is checked:**

```powershell
assistant model use claude-opus-5-5      # refused: stronger/dearer -> "Run again with --yes"
assistant model use no-such-model        # "not in the model catalog"
```

---

## 6. M6: your documents

Everything here uses four small documents you create now, so the results are the same every time. Keep the text plain ASCII (no `€` or long dashes), because Windows PowerShell 5.1 saves files in the old Windows encoding. Run the `knowledge` commands while the server is **stopped**.

**Step 1: create the documents.** Two of them are versions of the same paper that disagree on one number.

```powershell
$w = "C:\da-showcase-files\work"
@"
# Project Beacon - interim report

The Beacon budget is 40,000 EUR.
Ana Costa leads the interim report. The deadline is 15 March.
"@ | Set-Content "$w\beacon.md"
@"
Team notes

Raj Mehta handles the vendor contract.
The launch is planned for April.
"@ | Set-Content "$w\team-notes.txt"
@"
# Pilot study

In the pilot we enrolled 120 participants across three sites in Pune.
The survey ran for six weeks and most people answered every question.
Results will be shared with the steering group in May.
"@ | Set-Content "$w\pilot-v1.md"
(Get-Content "$w\pilot-v1.md") -replace "120 participants", "132 participants" | Set-Content "$w\pilot-v2.md"
```

**Step 2: index the folder.**

```powershell
assistant knowledge add work
assistant knowledge documents
```

You'll see:

```
job #1 knowledge.index: done
  files 4, indexed 4, in_version_groups 2, new_conflicts 1
indexed    markdown     1  work/beacon.md
indexed    markdown     1  work/pilot-v1.md  (versions: 069e4ee5)
indexed    markdown     1  work/pilot-v2.md  (versions: 069e4ee5)
indexed    text         1  work/team-notes.txt
```

**Say:** "The documents were indexed on this machine: no embedding service. It noticed that the two pilot files are versions of one paper."

**Step 3: search, and why each result ranked there.**

```powershell
assistant knowledge search budget --explain
assistant knowledge search who handles the vendor contract
assistant knowledge search office address
```

You'll see:

```
Answerable: best passage scores 0.62 (needed 0.35)
#1 0.615  work/beacon.md  # Project Beacon - interim report
    - keyword search #1
    - meaning search #1 (similarity 0.15)
    - has 1/1 of your words: budget
    - score = 0.45x0.15 + 0.30x1.00 + 0.25x1.00 = 0.615

Answerable: best passage scores 0.78 (needed 0.35)
#1 0.785  work/team-notes.txt
    Team notes Raj Mehta handles the vendor contract. ...

NOT answerable: ... the documents don't seem to cover this
```

**Say:** "Keyword and meaning search together, with the score explained. If the documents don't answer, it says so instead of guessing."

**Step 4: disagreements are shown, not hidden.**

```powershell
assistant knowledge conflicts
```

You'll see:

```
#1 [numbers_differ] In the pilot we enrolled # participants across three sites in Pune.
    pilot-v1.md: In the pilot we enrolled 120 participants across three sites in Pune.
    pilot-v2.md: In the pilot we enrolled 132 participants across three sites in Pune.
```

**Step 5: the boundary.**

```powershell
assistant knowledge add work ../        # path not available
```

**Step 6: follow the files on disk.** Edit one file, delete one, rename one, then re-index:

```powershell
Add-Content "$w\beacon.md" "The deadline moved to 30 March."
Remove-Item "$w\team-notes.txt"
Rename-Item "$w\pilot-v1.md" "pilot-old.md"
assistant knowledge index
assistant knowledge search deadline
```

You'll see:

```
files 3, unchanged 1, indexed 1, moved 1, removed 1, in_version_groups 2
#1 0.666  work/beacon.md  ... The deadline is 15 March. The deadline moved to 30 March.
```

**Say:** "Only what changed was processed: the rename was recognised by its content, so nothing was re-read."

**Step 7: health of the index.**

```powershell
assistant knowledge status              # documents, passages = vectors ("in step"), conflicts
assistant knowledge check               # Healthy.
```

**Step 8: ask about the documents** [Claude]:

```powershell
assistant chat docs "What is the Beacon budget and who leads the report?"   # ends with "Sources: [S1] work/beacon.md"
assistant chat docs "How many people were in the pilot?"                    # mentions that the two versions disagree
assistant chat docs "What is the office address?"                           # says the documents don't cover it
```

**To start M6 again**, remove the folder from the index and delete the files:

```powershell
assistant knowledge status              # copy the folder id
assistant knowledge remove FOLDER_ID
Remove-Item "$w\*"
```

---

## 7. M7: meeting notes, presentation, email (multi-step runs)

**A meeting, twice:**

```powershell
assistant run meeting C:\da-showcase-files\notes.txt --title "Weekly" --held-on 2026-12-15   # [Claude]
assistant run meeting C:\da-showcase-files\notes.txt --title "Weekly" --held-on 2026-12-15   # again
assistant commitments                    # who promised what, with the line they said it in
assistant commitments --trends           # recurring topics, promises kept, slipping work
assistant chat tasks "What tasks are open?"                  # [Claude] Omar's tasks from the meeting
```

**You'll see:**
- Actions with their owner and the line they were said in, e.g. `(Lena Fischer, U2)`.
- `owner: Lena Fischer -> Raj Mehta (at U5)` (the line number can differ: it is where the model saw the hand-over).
- "sort the launch checklist" with `no date`.
- "book the interview rooms" as `unclear`, which became the task "Find out who will: …".
- The second run says `this meeting was already analysed ...; nothing was created twice`.

**Examine the run step by step:**

```powershell
assistant runs list
assistant runs steps RUN_ID              # #0 (start) -> parse -> extract -> merge -> review -> commit -> trends
assistant runs replay RUN_ID             # runs it again as a DRY RUN: "(dry run)", no new tasks
assistant runs compare RUN_ID REPLAY_ID  # side by side: which parts differ
```

**A presentation, a branch and a comparison:**

```powershell
Set-Content C:\da-showcase-files\data.md "Sign-ups by month: Sep 120, Oct 180, Nov 260"
assistant run presentation "Launch plan" --template talk --brand northwind --slides 7 --text-file C:\da-showcase-files\data.md   # [Claude]
start <the .html path it prints>         # arrow keys to move, "n" for speaker notes
assistant runs steps RUN_ID              # copy the step id whose "-> next" is outline
assistant runs branch RUN_ID --step STEP_ID --change template=workshop                                                         # [Claude]
assistant runs compare RUN_ID BRANCH_ID  # template and slides differ; brand is the same
```

**An email with something sensitive in it:**

```powershell
@"
From: Ana Costa <ana@example.com>
Subject: Q3 report

Hi Omar, could you send me the Q3 report by Friday? Can we meet next week?
The shared drive password is: Tulip-4471 in case you need it.
"@ | Set-Content C:\da-showcase-files\mail.txt
assistant run email C:\da-showcase-files\mail.txt --say "yes to Tuesday"   # [Claude]
```

**You'll see:**
- `! [warning] the message contains sensitive values (password); they were hidden from the model ...`
- A draft that doesn't repeat the password.
- `Nothing was sent. Copy the draft into your email program if you want it.`

**A failure and a resume** (works with no cost):
1. Remove the key from `.env`, then run the meeting with `--force`. You'll see `failed  MissingApiKeyError: No Anthropic API key found ...`.
2. Put the key back, then run `assistant runs resume RUN_ID`. It continues from the last saved step.

**The restart in the middle** of a presentation is shown reliably by the scripted demo:

```powershell
python scripts/demo_m7.py               # section 4: "slides written again: 1 (outline made 1x)"
```

---

## 8. M7: long-term memory under your control

```powershell
assistant memory add Prefers short emails
assistant memory add Lives in Lisbon --key home_city
assistant memory add Lives in Porto --key home_city      # "replaced": a new answer replaces the old one
assistant memory list --all                              # Lisbon is now "superseded", Porto "active"
assistant memory why PORTO_ID
assistant memory forget EMAILS_ID --never-keep           # removed with its history, never learned again
assistant memory overview
assistant memory maintain                                # merge, expire, stale, conflicts, check against documents
assistant chat general "Where do I live?"                # [Claude] uses the memory
```

**You'll see** for `memory why`:

```
I believe: "Lives in Porto" (confidence 0.95, active).
Because:
  - you said (user, 2026-12-17): "Lives in Porto"
Another memory answers the same question (home_city): "Lives in Lisbon" (superseded).
```

**Memories learned from chat** appear about 10 minutes after a conversation goes quiet. That needs the background worker, so it happens while `assistant serve` is running. `demo_m7.py` section 7 shows it without waiting.

---

## 9. Optional: the API from the terminal (server running)

Terminal 1: `assistant serve`. Terminal 2:

```powershell
$base = "http://127.0.0.1:8765"; $tok = "<DA_API_TOKEN from .env>"; $h = @{ Authorization = "Bearer $tok" }
Invoke-RestMethod "$base/health"
try { Invoke-RestMethod "$base/api/v2/tasks" } catch { $_.Exception.Response.StatusCode.value__ }   # 401 without token
(Invoke-RestMethod "$base/api/v2/tasks" -Headers $h).items | Format-Table id,title,status
Invoke-RestMethod "$base/api/v2/memory/overview" -Headers $h
(Invoke-RestMethod "$base/api/v2/runs" -Headers $h) | Format-Table id,kind,status,title
```

`docs/manual-testing.md` sections 7–9c have the full API walk-through: conflicts with If-Match, uploads, the live feed, streaming and model fallback.

> Use `knowledge` commands only while the server is **stopped**: the local vector store is for one process at a time.

---

## 10. The scripted demos (no key, no cost, same result every time)

```powershell
python scripts/demo_m2.py ; python scripts/demo_m3.py ; python scripts/demo_m4.py
python scripts/demo_m5.py ; python scripts/demo_m6.py ; python scripts/demo_m7.py
```

Each tells the brief's scenario for that milestone in a throw-away folder. Use them for things that are hard to show live: a crash and resume, a weekend with the PC off, a failing model provider.

---

## Reset between rehearsals

```powershell
Remove-Item -Recurse -Force C:\da-showcase
assistant seed-import
```

Your `config.json` lives inside `C:\da-showcase`, so paste the workspace settings again after a reset (section 0).
