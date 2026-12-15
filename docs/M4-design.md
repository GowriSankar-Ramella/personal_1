# M4 Design note: background work

```
 request ──> service ──> SQLite (same transaction) ──┬── record changed
                                                     └── jobs rows (hook deliveries, upload checks...)
                                     after commit: wake ──> dispatcher thread
 scheduler tick (every 5 s) ──> jobs rows                     │ limiter: total + per kind, paused kinds
                                                             v
                                       pool (≤4 threads) ── handler(job) ──> done / retry / dead / cancelled
                                                             │
                                   feed.publish(...) ──> WebSocket /api/v2/feed (one stream, all topics)
```

## Where each requirement is met

| Requirement | Where | How |
|---|---|---|
| Endpoints stay responsive | `limiter.py`, `worker.py`, `api/background.py` | Slow work becomes a job (`202 Accepted`). Background threads are capped. Blocking work in async endpoints runs in a thread pool. Imports commit in small batches. Tested: 12 jobs running and requests still under 0.5 s. |
| Output bit by bit, stoppable | `api/streaming.py` | SSE `start`/`chunk`/`end` events. Before each piece it checks for a disconnect and for a stop flag set by `POST /streams/{id}/stop`. |
| Queue that survives restarts | `jobs.py`, `jobs` table | Priority, then `run_at`, then arrival order. Leases and `recover()` handle a crash. Retries wait 5 s, 10 s, 20 s… up to a cap, then the job is **dead** and waits for the user. `PermanentJobError` is not retried. |
| Work limiter | `limiter.py` | `max_background_jobs` in total (live setting), plus per kind: 1 hook delivery, 1 import, 2 upload checks. |
| Missed-work rule per kind | `scheduler.py`, `job_handlers.py` | run_late: reminders. merge: briefing, clean-up. drop: event alerts. Each outcome is a job row with a `reason`. |
| Scheduled one-off and repeating jobs | `scheduler.py`, `schedules` table | RRULE on wall-clock time (the M3 rules). `local` zone follows the user. Job history is kept in `jobs` (`GET /schedules/{id}/runs`). |
| Resumable, checked uploads; cancellable imports | `uploads.py`, `run_import` | Offset protocol. Checks for content against type, programs, zip bombs, checksum and boundary. Never overwrites. Import cancel takes effect at the next batch; work already saved is kept, and a re-run skips it. |
| One live progress feed | `feed.py`, `/api/v2/feed` | Topics `jobs`, `uploads`, `reminders`, `alerts`, `briefing`. Sequence numbers, with `since=` replay and a `lagged` flag. |
| Caching without stale data | `cache.py`, triggers in migration 0004 | Each cached value is keyed by the change counters it was built from. Not cached inside a transaction that changed events itself. |
| Job and queue observability | `worker.py`, `jobs.py`, `scheduler.py` | One run per attempt. `job.queued/start(waited_ms)/retry/dead/cancelled/done/dropped/merged/recovered`, `schedule.missed`, `cache.build`, `stream.*`, `feed.*`. |
| Stretch: pause parts of the queue | `paused_job_kinds` setting | Live (also via `PATCH /settings`). Paused jobs stay queued. |
| Stretch: why a job was dropped or delayed | `jobs.reason` | For example "running late: it was due Mon 07:30…", "753 runs … missed; dropped: …", "attempt 2 of 5 failed (…); retrying in 10s". |

## Choices and why

- **Threads, not asyncio or processes, for jobs.** The work is mostly I/O: SQLite, files, subprocesses for hooks, and later LLM calls. Threads keep the handlers plain synchronous code that reuses the M2/M3 services unchanged. A process pool would need every handler and its data to be picklable. The stretch "move a heavy step to another process" is left for M6 indexing, where there is real CPU work (embeddings).
- **A dispatcher plus pool, not N polling workers.** One thread claims jobs only when the limiter has room. The limiter is the single place that decides "how much runs at once", and an idle app does one tiny query a second.
- **The lease is renewed by the dispatcher** every 5 s for the jobs it runs, and expires after 60 s. After a crash, interrupted jobs come back within a minute (immediately at startup). An interruption counts as an attempt, so a job that kills the app can't loop forever.
- **Job outbox.** Hook deliveries and upload checks are queued in the caller's transaction. A change and its notifications are saved together or not at all. The feed and the worker are only told after the commit (`after_commit`).
- **Dedupe keys with a partial unique index** (`status IN ('queued','running')`). A schedule can't enqueue the same occurrence twice, and pressing "import" twice gives the same job.
- **Missed rules decided per kind, not per job.** The kind decides what "late" means. A reminder late by 2 hours is still useful; a "starts in 15 minutes" alert is not.
- **Floating vs. fixed zone for schedules.** Personal routines (briefing, pills) follow the user; a call with someone abroad can be pinned. Calendar events (M3) stay pinned because other people share them.
- **SSE for answers, a WebSocket for the feed.** SSE is plain HTTP that any client can read. The feed is a long-lived two-way channel (ping, and later subscribing to more topics). Browsers can't set headers on a WebSocket, so the token may also come as the sub-protocols `bearer, <token>`.
- **Triggers for cache invalidation**, rather than invalidating in Python code. They catch every writer, including the CLI, another process, or a manual `UPDATE`.

## Deviations and limits
- New endpoints exist in v2 only; v1 is frozen, as the M3 versioning policy says.
- A cancel stops a running job at its next progress point. A hook script that is already running finishes; its timeout bounds it.
- A delivery that is retried may arrive after later ones. Each message carries its time and record version.
- Rate limiting doesn't apply to the WebSocket feed (it's one connection, authenticated once).
