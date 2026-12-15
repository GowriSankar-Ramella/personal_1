# M3 Design note

## Layers

```
HTTP client ─> middleware (run id, limits) ─> routes.py (auth, If-Match, Idempotency-Key)
                                                   │
agents (M5), jobs (M4) ─────────────────────────> services.py (rules) ─> Store (M2) ─> SQLite
                                                   │                  └> Boundary ─> files
                                                   └─ same transaction ─> hook.deliver jobs ─> worker (M4) ─> local scripts
```

## Requirement map

| Requirement | Where | How |
|---|---|---|
| Service layer for calendar, tasks, notes and files | `services.py` | `TaskService`, `NoteService`, `CalendarService`, `FileService`. `test_services_work_without_the_api` proves the rules hold without HTTP. |
| Local HTTP API with docs you can try in the browser | `api/app.py`, `api/routes.py` | FastAPI. `/docs` uses the Swagger files bundled with `swagger-ui-bundle`, with no CDN. |
| Consistent, safe errors | `api/errors.py` | Always `{"error": {code, message, run_id, details}}`. No stack traces and no echo of the values sent. Unexpected errors give a generic 500 with a run id. |
| Access protection | `require_token`, `check_can_serve`, `Settings._local_only`, `TrustedHostMiddleware` | One bearer token, compared in constant time. Loopback only, local Host header only, no CORS. |
| User-defined access boundary | `boundary.py`, the `workspaces` setting | See the rules below. |
| Stale updates and safe retries | `version_from` / `If-Match`, `api/idempotency.py` | 428, 409 (or a merge), 412 for files. Idempotency keys are stored in the same transaction as the write. |
| Repeating events with exceptions, time zones and clock changes | `domain.parse_rule`, `recurrence.py`, occurrence endpoints | Expanded on local wall-clock time. Overrides are keyed by the occurrence's original start. Rules for missing and repeated times are documented in the module. |
| Rate and size limits | `api/middleware.py` | 429 with `Retry-After`, 413, 411. All of them can be changed while running (`PATCH /api/v2/settings`). |
| Versioning, with a plan to retire old versions | `build_router(1/2)`, `guard` middleware | See the versioning policy below. |
| Event hooks | `hooks.py`, the `hooks` setting, `GET /hooks/deliveries` | Change JSON on stdin, after the commit, in the background, and recorded (stretch: "what each script was told"). |
| Request-level observability | `observe` middleware | One run per request, with `X-Run-Id`. The duration and status code are recorded; the query string is not. |
| API tests without network | `tests/test_api.py` | FastAPI `TestClient`, in-process. |
| Stretch: repeating events shown correctly when the calendar is read | `GET /calendar` | `local_start` is given in the event's own zone. |
| Stretch: clash hints | `find_clashes` | `clashes` in create and update responses. Clashes compare real instants, not wall-clock times. |

## The access boundary (what every later milestone must follow)

1. **Name, not path.** Callers name a workspace and give a path relative to it. Full paths are never accepted.
2. **Check the real path.** `..`, drive letters, `:` (Windows alternate streams) and NUL characters are refused. The real path, with links and junctions followed, must be inside the workspace. The check uses `os.path.commonpath`, so `workspace-old` doesn't count as inside `workspace`.
3. **Don't confirm existence.** A refused path and a missing path outside the workspace give the same answer: `404 path_not_available`.
4. **Hidden stays hidden.** Names starting with `.` are refused, and left out of listings, unless `include_hidden_files` is on.
5. **Listings show only what's allowed.** A link pointing outside doesn't appear at all.
6. **Changing the boundary is deliberate.** It can be changed only by editing `config.json` (it takes effect live), never through the API. It can't include the assistant's data folder.
7. **Later milestones.** M6 indexing and M8 rules call `Boundary.resolve`, `Boundary.list` and `Boundary.contains`. They never call `open()` on a path from outside.

## Versioning policy

- The version is in the URL: `/api/v1`, `/api/v2`.
- A new version is made only for a change that would break callers. For example, v2 wraps lists in a page object.
- The old version stays for at least **6 months** after its successor ships. Its responses carry `Deprecation: true`, `Sunset: <date>` and `Link: </api/v2/>; rel="successor-version"`.
- After the sunset date, the old router is removed. From then on, requests to it get the standard 404 error.

## Error codes

| Status | `code` | When |
|---|---|---|
| 400 | `bad_request` | A data rule was broken (for example, editing a non-repeating event's occurrence). |
| 401 | `unauthorized` | The token is missing or wrong. |
| 404 | `not_found`, `path_not_available` | The record doesn't exist, or the path is outside the boundary. |
| 409 | `conflict` | Someone else changed the same fields. `details` gives `current_version` and `fields`. |
| 411 / 413 | `length_required`, `request_too_large`, `file_too_large` | A size limit was exceeded. |
| 412 / 428 | `precondition_failed`, `precondition_required` | `If-Match` is stale or missing. |
| 415 | `not_a_text_file` | The file isn't UTF-8 text. |
| 422 | `invalid_request`, `invalid_reference`, `invalid_setting`, `idempotency_key_reused` | The input is invalid. |
| 429 | `rate_limited` | Too many requests. A `Retry-After` header says when to try again. |
| 500 | `internal_error` | A bug. Quote the `run_id`. |

## Why these choices

- **If-Match / ETag** is the standard HTTP way to say "I'm changing what I saw", and it uses the M2 version counter with no extra work.
- **Idempotency keys stored in the same transaction** as the write: a crash can't leave the write without its stored answer, or the answer without its write.
- **Hooks as local commands with JSON on stdin**, rather than webhooks. Nothing goes over the network, any language can read stdin, and the brief says "local scripts".
- **Expanding repeats on local time** is what people expect ("my 9 am meeting"), and it's how calendar apps behave.
