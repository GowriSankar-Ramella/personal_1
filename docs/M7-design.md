# M7 Design note: Multi-step runs and long-term memory

## The pieces

```
 API /api/v2/runs/{kind}  ·  CLI `assistant run ...`
        │ RunService.start(): check input (prepare), same input again? -> the existing run
        ▼
 runs table (status, input, result, cost)  +  M4 job "run.execute"
        │ worker
        ▼
 RunService.execute()  graph.stream(..., durability="sync")  ── each step ──► checkpoints.sqlite (LangGraph)
        │                                                     └─ each step ──► feed topic "runs"
        ▼
 meeting.py      parse → extract ×N ∥ → merge → review ⟲ revise → commit → trends
 presentation.py gather → outline → write ×N ∥ → assemble → check ⟲ revise → render (slides.py)
 email.py        parse → screen → summarize ∥ find_asks → draft → check ⟲ revise
        │ every model call: RunEnv.ask_json → M5 gateway (assistant = the run kind, meta.flow_run = run id)
        ▼
 result saved on the run · tasks / meetings / commitments through the M3 services

 memory.py  MemoryService: remember · learn · explain · correct · confirm · forget · maintain · for_prompt
            jobs: memory.learn (after a quiet conversation), memory.maintain (daily 04:00)
```

## Runs

**A run is a LangGraph thread.** The thread id is the run id. Every step's state is written to `<data>/flows/checkpoints.sqlite` as soon as the step ends. For a parallel step (`Send`), each finished branch is written too, so after a crash only the unfinished branches run again. This was checked by experiment before building: resuming *with* a checkpoint id re-runs every branch; resuming with only the thread id re-runs only the missing ones. `execute()` therefore always resumes with the thread id.

**Why an M4 job executes it.** Jobs already have a lease, retries with growing waits, cancel, priority and limits. If the service stops in the middle, the lease runs out, the job starts again, and the graph continues. The CLI has no background worker, so it runs the job in the foreground.

**What a step can reach.** The app context cannot be saved in the state, so steps find it by run id in a small registry (`_LIVE`). If a step runs without one (a bug), it raises a temporary error instead of crashing.

**Errors are sorted once, in `execute()`:**

| error | kind | what happens |
|---|---|---|
| model exhausted after gateway retries and fallbacks, timeout, connection | temporary | run `waiting`, job retried later; after `job_max_attempts` → `failed` |
| bad input, no API key, model request refused, rule broken | permanent | run `failed` with the reason; `resume` after fixing it |
| unusable model JSON | — | the step retries itself (3×); then permanent |
| `JobCancelled` | — | run `cancelled`; `resume` continues |

**Parallel partial failure (`branch_rule`).** Each branch catches its own unusable answers and reports `failed: true` rather than raising, so the other branches' work is kept. The step after the fan-in counts them: below `run_min_branch_success` → permanent failure; otherwise it continues, marks the result `partial` and lists what is missing. What "dropped" means depends on the run: a missing part of a transcript is left out; a slide that can't be written falls back to its outline (marked on the slide); a missing email summary is simply not shown. A *temporary* error in a branch is not caught: the whole run waits, and on resume only that branch runs again.

**Self-check loops** are conditional edges: `check → revise → check` until there are no problems or `run_max_revisions` is reached. The code checks what code can check (template and brand rules, secrets in a draft, unsafe promises); the model critiques the rest. After the limit, the presentation's `tidy_deck` makes the fixes that need no judgement (shorten bullets, remove banned words, add a closing slide). Anything still wrong goes into `unresolved_problems`.

**Replay, branch, compare.**
- `replay(run, step)` copies the step's checkpoint into a new thread (`saver.put`) and runs it as a new run, with `parent_run_id` and the step recorded.
- `branch` does the same, then `update_state(changes)`, for example `{"template": "workshop"}`.
- Both are dry runs by default (`options.dry_run`): `commit` only reports what it *would* create.
- `options.model` makes a variant with another model. `compare(a, b)` lists every result part side by side, with list items only in A or only in B, and both runs' costs.

**Cost** of a run = the sum of its model calls in `llm_calls` (`meta.flow_run`).

## The meeting analyzer
- **Parse** "Name: text" lines into utterances U1, U2… A line without a speaker continues the previous one. A first name used alone becomes the full name when it is unique ("Omar" = "Omar Haddad"). The user's aliases map to `user_name`.
- **Extract** in parallel parts of 30 lines with 3 lines of overlap, so a promise across a boundary is seen whole.
- **Merge:**
  - the same action twice (word overlap ≥ 0.5) is one action, and the later owner wins;
  - every owner change is recorded with the line where it happened;
  - an action whose cited lines don't exist is dropped.
- **Commit is idempotent:**
  - the meeting id is a hash of the normalised text;
  - a commitment is matched by its words within the meeting;
  - a task is created only once per commitment (`task_id`);
  - closing an earlier commitment needs a cited line.
- **Following up:**
  - a daily job (`commitments.review`) closes commitments whose task is done;
  - it announces overdue ones, and undated ones open ≥ 14 days, as `commitment.slipping` (hook event) and on the feed (`commitments`).

## The presentation creator
- Templates extend each other: `base` → `talk` → `workshop`, and `base` → `report`. Layouts and CSS add up; rules are overridden by the child.
- Brands are JSON rules: colours, font, footer, bullet limits, banned words, tone. They are validated so a brand file cannot inject CSS or HTML.
- Charts are SVG drawn from the slide's numbers. Pictures are generated SVG patterns. Everything is escaped. The file loads nothing from anywhere else, and the API serves it with a `default-src 'none'` Content-Security-Policy.

## The email assistant
- **Screening is code, before any model call.**
  - Card numbers (Luhn check), IBANs, one-time codes, passwords and API keys (M1 redaction) become placeholders.
  - Orders aimed at the assistant, credential requests, urgent payment pressure and disguised links become warnings.
- The raw message is dropped from the run's state after screening.
- The draft is checked:
  - it must not contain a placeholder or a number;
  - it must not promise a payment or credentials;
  - it must not claim that something was already done.
- Asks become *suggested* tasks; nothing is created and nothing is sent.

## Memory
| | |
|---|---|
| **source** | `evidence`: every source with its quote, time and effect (stated, learned, confirmed, contradicted, supported, merged, corrected) |
| **confidence** | user stated 0.95 · learned 0.7 · +0.1 each confirmation · −0.2 each contradiction |
| **status** | active · conflict (used, marked uncertain) · stale · expired · superseded |
| **key** | the question a fact answers (`home_city`): a new answer from the user supersedes the old one; an inferred different answer makes both `conflict` |

- **Learning.** After a conversation has been quiet for `memory_learn_delay_minutes`, a job asks the model for facts the *user* stated. Each fact must name the message and quote it, and the quote is checked against the message. `memory_progress` remembers how far each conversation was read.
- **Maintenance** (daily):
  1. Merge near-duplicates, keeping both sets of evidence.
  2. Mark expired facts.
  3. Mark stale the learned facts not confirmed for `memory_stale_days`.
  4. Mark `conflict` when the same key has different answers.
  5. Check up to 20 facts against the M6 documents (model verdict: agrees / contradicts). A contradicting document becomes evidence and the fact becomes `conflict`.
- **"Why do you believe this?"** `explain()` gives the sources, quotes, history (M2), related memories and what to do about a conflict.
- **The user's controls:**
  - correct and confirm (both 0.95, and they settle a conflict);
  - forget (to the trash);
  - forget with never_keep: purged with its history, and a *fingerprint* (hash of its words) is blocked so it is not learned again. Only the user explicitly asking to remember it lifts the block.
- **Prompts.** Assistants get `for_prompt()`: active and conflicting facts above `memory_min_confidence`. Conflicting facts are marked "uncertain: ask the user".

## Tested (tests/test_runs.py, test_memory.py, test_runs_api.py; `tests/run_fixtures.Brain` plays the model)
- Omar's transcript: who owns what, the owner change, the undated promise, unowned work, two tasks only.
- Running it twice, or with force, creates nothing new.
- A later meeting closes an earlier promise; trends; slipping a month later; the daily review.
- A restart mid-presentation redoes only the failed slide.
- A part or slide that keeps failing is dropped and reported; too many failures fail the run.
- The critique limit; code tidy-up after the limit.
- Steps, branch and compare, replay as a dry run, cancel and resume, feed messages, run cost, a missing key, model variants.
- Email: secrets masked, scam flags, an unsafe draft revised, partial results.
- Memory: provenance and explain, confirm vs replace vs conflict, learning only with real quotes, shared across assistants, never keep and the block, the trash, correct, maintenance, a document contradiction, the overview.
- No network connection during runs; API and CLI.
