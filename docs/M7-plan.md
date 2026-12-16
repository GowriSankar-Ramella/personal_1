# M7 Plan: Multi-step assistants and long-term memory

## Goal
Three assistants that work as clearly defined multi-step processes (LangGraph), plus a long-term memory that the user controls and can question:
- **meeting notes:** transcript → summary, decisions, actions with owners and the lines they come from, tasks for the user, commitments followed until closed, trends across meetings;
- **presentations:** topic or document → one self-contained HTML file, built from templates that extend each other, in a brand, with charts and pictures;
- **email:** a message → a safe draft reply, what is being asked, and warnings. It never sends anything.

Every run can be stopped and continued, examined step by step, replayed, branched and compared.

## Decisions
- **One way to run them all** (`runs/engine.py`).
  - Each run is a LangGraph graph with a SQLite checkpointer (`<data>/flows/checkpoints.sqlite`). One run is one thread.
  - Every step is saved as it finishes (`durability="sync"`), including each finished branch of a parallel step.
  - The run is executed by an M4 job (`run.execute`). After a crash, the job's lease runs out and the job starts again, and LangGraph continues from the last saved step.
  - Progress goes to the M4 live feed (topic `runs`).
- **Failures.**
  - *Temporary* (the model service is down after the gateway's own retries, timeouts): the run waits and its job is retried later; finished work is kept.
  - *Permanent* (bad input, no API key, unusable model answers after three tries): the run fails at once, with the reason.
  - *Parallel:* a branch that fails for good is dropped if at least `run_min_branch_success` (50%) of the branches worked. The result is marked partial and says what is missing. Otherwise the run fails.
- **Self-checks.** Code checks the rules it can check (brand, template, secrets in a draft); the model critiques the rest; the model revises. At most `run_max_revisions` (2) rounds. Whatever is still wrong is reported, never hidden.
- **Replays and branches are new runs.** They copy a saved step into a new thread. They are dry runs by default: nothing is created in the user's data.
- **Nothing twice.**
  - The same input again returns the existing run.
  - A meeting is identified by its text, an action by its words. Running it again updates instead of creating.
- **Memory** lives in the existing records (M2: history, trash, search), with new columns: key, kind, status, evidence, confidence, expiry. A daily job merges, expires, marks stale, finds conflicts and checks facts against the M6 documents. Learning from conversations runs after a conversation has been quiet for 10 minutes, and only keeps facts whose quote is found in the user's message.

## Risks
- **Model output is unreliable** (made-up owners, dates, numbers). Every action must point at a real transcript line; chart numbers must come from the material; facts learned must quote the user.
- **Changing the graph breaks saved runs.** A run started with an older graph may not resume. Mitigation: graphs are versioned with the code; such a run can be replayed from its first step.
- **Sensitive content reaching the model.** The email is screened by code *before* any model call; secrets are replaced by placeholders.
- **Cost of self-checks and document checks.** Fixed limits (2 revisions, 20 memory checks a day). The run's cost is recorded.

## Assumptions and unknowns
- Transcripts are text with "Name: words" lines (optionally with times). Other formats fail with a clear message.
- "The user" in a meeting is `user_name` (plus `user_aliases`). Tasks are made only for the user's own actions and for actions nobody owns.
- No email account is connected. The user pastes the message and copies the draft.
- The "company style" is a brand file the user writes (`<data>/flows/brands/<name>.json`). "Northwind" is a made-up example.
- The brief's "knowledge graph" from M6 does not exist as such. Trends come from the saved meetings and commitments (gap log).

## Done when
- [x] Meeting: owners with sources, owner changes recorded, "I'll sort that" without a date kept, unowned work flagged, user's tasks created once, earlier commitments closed when said done, trends and slipping promises.
- [x] Presentation: HTML in one file, template inheritance, brand rules checked, SVG charts and pictures, survives a restart without redoing finished slides.
- [x] Email: secrets masked before the model, scams and injected orders flagged, draft checked, suggested tasks not created, nothing sent.
- [x] Runs: steps, resume, cancel, replay, branch, compare; parallel partial-failure rule; revision limit; feed progress; temporary vs permanent failures.
- [x] Memory: source and confidence for every fact; "why do you believe this?"; merge, duplicates, expiry, stale, conflicts (also with documents); correct, confirm, forget, never keep.
- [x] Stretch: template choice; two variants compared (`options.model` on a replay); an overview of what it knows.
- [x] Tests with fake models only; earlier milestones still pass.
