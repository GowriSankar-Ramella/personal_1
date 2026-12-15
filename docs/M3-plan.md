# M3 Plan: Service layer and local API

## Goal
Expose calendar, tasks, notes and files through a local HTTP API. The rules live in a service layer that agents will also use (M5). Everything stays inside folders the user names.

## Decisions
- **Service layer** (`services.py`): plain Python methods, independent of HTTP. `AppContext.unit_of_work()` gives one transaction, then tells hooks after the commit. The API only translates HTTP to and from service calls.
- **FastAPI**, with two versions:
  - `/api/v2` is current.
  - `/api/v1` is deprecated. Its list responses are bare arrays, and every response carries `Deprecation` and `Sunset` headers.
  - The `/docs` page is served with Swagger files from this machine.
- **Access protection:**
  - It listens on 127.0.0.1 only (settings refuse anything else).
  - One bearer token, compared in constant time.
  - The Host header must be a local name.
  - No CORS.
  - The app refuses to start without a real token.
- **Access boundary:** callers name a *workspace* plus a *relative path*. All refusals give the same "path not available" message. Symlinks and junctions are resolved before the check, and hidden files are refused by default. Workspaces can't overlap the assistant's own data folder. The boundary can't be changed through the API.
- **Stale copies:** `ETag` is the version number, and every change requires `If-Match`. Missing gives 428. Out of date gives 409, or a merge if other fields changed (M2 rule). Files use a content-hash ETag.
- **Retries:** an `Idempotency-Key` stores the response in the same transaction as the write. Same key and same request replays the stored answer; same key with a different request is refused.
- **Repeating events:** an RRULE (the standard iCalendar repeat-rule format) is expanded on local wall-clock time. Moved or cancelled occurrences are stored on the event as overrides. Clocks that jump forward push a missing time later; clocks that go back use the first of the two times.
- **Limits:**
  - token-bucket rate limit, giving 429 with `Retry-After`;
  - body size limit, giving 413, and 411 if no length is sent;
  - file size limit, giving 413.
  All of them can be changed while running.
- **Hooks:** the user configures commands that receive the change as JSON on stdin. They run after the commit, in the background, and every delivery is recorded.
- **Observability:** each request is one run, with a run id, duration and status code, and an `X-Run-Id` response header. The query string is never stored.

## Risks
- Path tricks: `..`, absolute paths, other drives, links and junctions, Windows stream names (`file:stream`), look-alike folder names.
- Blocking the event loop with database work. Endpoints are plain `def` functions, so FastAPI runs them in a thread pool.
- A retried create running twice; a stale tab overwriting newer work.
- Daylight-saving bugs in repeating events.
- The docs page quietly loading files from the internet.
- A hook script slowing down or crashing the API.

## Assumptions
- One user, so one rate-limit bucket per client address.
- Hooks are local programs the user trusts. In M3 each delivery is tried once; M4 adds retries.
- Natural-language dates come later, through the LLM (M5).

## Done when
- [x] Every requirement in the brief has an automated test (in `tests/test_api.py` and `tests/test_boundary_and_recurrence.py`).
- [x] `assistant serve` works, and `/docs` works with no internet connection.
- [x] Every M1 and M2 test still passes.
