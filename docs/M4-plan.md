# M4 Plan: Concurrent work, streaming and background jobs

## Goal
Keep the assistant responsive while slow work runs:
- many requests at once;
- answers that arrive bit by bit and can be stopped;
- big uploads and long imports;
- jobs that run reliably while the user is away, including when the laptop is off.

## Decisions
- **The queue is a table in the existing SQLite database** (`jobs`). There is no broker, Redis or Celery (the brief forbids them), so the queue survives restarts for free.
  - Taking a job is one short `BEGIN IMMEDIATE` transaction, so no job is taken twice.
  - A running job holds a lease that the worker renews. When the app dies, the lease runs out and the job goes back into the queue.
- **One dispatcher thread plus a small pool** (at most 4 threads), started by `assistant serve`. A work limiter allows `max_background_jobs` jobs in total (default 2, changeable live) plus a limit per kind. Requests run in FastAPI's own thread pool and never wait for a limiter slot.
- **Retries:** waits double from `job_retry_base_seconds` (5 s) up to a cap (15 min), for up to `job_max_attempts` attempts (5).
  - After the last attempt the job is **dead**. It is kept with its error, announced on the feed and to hooks (`job.dead`), and the user can retry it.
  - Errors that retrying can't fix (`PermanentJobError`) go straight to dead.
- **Schedules** reuse the M3 repeat rules (iCalendar RRULE on wall-clock time) and store how far they have been checked (`checked_until`). A schedule's timezone is either `local` (follow the user's timezone setting) or a fixed zone.
- **Missed work:** each job kind has one rule.
  - Reminders **run late** and are marked as late.
  - The daily briefing and the clean-up are **merged**: one run covers everything missed.
  - Event alerts are **dropped**, with one record that says why.
- **Hooks move onto the queue**, keeping the M3 promise of retries. Delivery jobs are saved in the same transaction as the change that caused them.
- **Uploads** use a simple resumable protocol (`POST`, then `PUT` pieces with `Upload-Offset`, then `GET` to resume). A background job checks the file before it enters the workspace: does the content match the type, is it a program, is it a zip bomb, does the checksum match, is it inside the boundary.
- **Streaming** uses Server-Sent Events. The client stops a stream by disconnecting or with `POST /streams/{id}/stop`.
- **One live progress feed** over a WebSocket at `/api/v2/feed`. It accepts a topic filter, and `since=` replays what a reconnecting client missed.
- **Cache:** calendar expansion and the briefing are cached. Each table has a change counter, raised by database triggers, so a cached value is never stale, even after another program writes to the database.
- **Observability:** every job attempt is a run. It records `job.start` (with the time spent waiting), `job.retry`, `job.dead`, `job.cancelled` and `job.done`. Queueing, dropping, merging, recovering and schedule firing are recorded as well. Streams and feed connections get their own runs too.

## Risks
- SQLite allows one writer at a time: a long job holding the write lock would freeze the API. Mitigation: jobs keep transactions short, and imports commit every 20 items.
- Blocking the event loop: async endpoints that write files or query the database. Mitigation: file and database work goes through `run_in_threadpool`.
- A job that crashes the app and is restarted forever. Mitigation: interrupted runs count as attempts, and the job dies after the maximum.
- Daylight-saving mistakes in schedules, travel across zones, and a schedule firing twice after a crash.
- A long time offline creating thousands of jobs (an alert every 5 minutes for a week). Mitigation: per-kind missed-work rules, and a 60-day look-back limit.
- Uploads whose name lies about the content; half-finished uploads filling the disk.
- Flaky tests caused by threads. Mitigation: tests pass in the time explicitly and drive the worker synchronously. Only one test uses real threads.

## Assumptions
- One app instance per data folder. Several would still be safe (claims are atomic), but this is not a goal.
- A job handler may run more than once (for example after a crash). Handlers are written so this is harmless: stable ids, dedupe keys.
- "Reminder" means telling the feed and the hooks. There is no desktop pop-up (there is no UI).

## Done when
- [x] Every bullet of the brief has a test (`tests/test_jobs.py`, `tests/test_background_api.py`).
- [x] `assistant serve` runs the scheduler and worker; the WebSocket feed and SSE stream work against the real server.
- [x] `python scripts/demo_m4.py` shows Lena's scenario.
- [x] Every M1–M3 test still passes (hooks now go through the queue).
