# M2 Design note

## Layers

```
rest of the app ──> Store (store.py) ──> Repository per kind (repository.py) ──> ORM rows (models.py) ──> SQLite
                     │                                                      └─> record_history, search_index
                     └─ uses pydantic records from domain.py in and out
```

## Requirement map

| Requirement | Where | How |
|---|---|---|
| Lasting SQLite storage for tasks, events, notes, conversations, workflows and memory | `models.py`, `db.py` | One table per kind. Connection settings: WAL mode, `synchronous=FULL`, foreign keys on, 5 s busy wait. |
| Safe structure changes, with going back | `migrations/`, `db.init_db`, `assistant db ...` | Alembic. The app backs up and upgrades at start-up. `0002` adds a column **and converts existing data** (stretch). `downgrade` is supported. |
| A data-access layer that hides storage | `Store`, `Repository` | Callers pass and receive domain records. No SQL outside the data layer. |
| Documented relationship rules | `store.RELATIONS`, the table below | Enforced by foreign keys for permanent deletes, and by the repository for the trash. |
| Full-text search across notes, tasks and messages | `Store.search`, FTS5 `search_index` | Also covers projects, events, conversations and memories. Title matches count five times. `to_fts_query` quotes every word. |
| Change history with restore | `record_history`, `history`, `get_version`, `restore_version` | A full copy of the record after every change. Old copies are upgraded with `load_record` when read. |
| Two writers on one record | `Repository.update`, `_check_mergeable` | Optimistic: merge when the fields differ, `ConflictError` when they overlap. `BEGIN IMMEDIATE` makes the check-and-write atomic. |
| Data-keeping rules | `retention.py`, `assistant retention` | Plain-language `RULES`. `preview(days_ahead=N)` shows what expires soon (stretch). `apply` removes it in one transaction. |
| Soft delete and restore (stretch) | `delete` / `undelete` / `purge` | The trash is kept for `trash_days`. `deleted_with` remembers which parent took a child to the trash. |
| Tests never touch real data | `tests/conftest.py` | A temporary data folder per test; the `engine` fixture builds a fresh database. |
| Observability | `db.migrate`, `retention.apply`, merges and conflicts | Recorded through `obs` as steps and events. |

## Relationship rules

| When you… | Tasks of a project | Notes / events of a project | Messages of a conversation |
|---|---|---|---|
| delete (to the trash) | go to the trash with it | stay, still linked | go to the trash with it |
| restore from the trash | come back, but only those that went with it | unchanged | come back with it |
| purge (forever) | removed forever, with their history | stay; the link is cleared (and recorded in history) | removed forever |

- A new or changed record can't link to something missing or in the trash.
- A task can't be restored while its project is still in the trash.

## Why these choices

- **Optimistic merge rather than locking a record while someone edits it.** Edits come from scripts, jobs and browser tabs that may never "unlock". Merging different fields keeps both people's work, and refusing same-field clashes never silently loses an edit.
- **A full copy per version rather than diffs.** Restoring is a single read, at the cost of disk space. Retention prunes old copies after `retention_days` but always keeps the latest.
- **Keeping the search index in application code rather than triggers.** Index updates, trash and restore sit next to each other in one file that's easy to read.
- **Sync SQLAlchemy rather than async.** SQLite is a local file and is fast. In M3, FastAPI runs sync handlers in a thread pool, which keeps the code simple (see the gap log).
- **`UTCDateTime`.** SQLite has no datetime type, and SQLAlchemy's default silently drops the time zone. We store fixed-width UTC text, which also sorts correctly.

## Bug found while testing

Restoring a project briefly also restored a task that had been deleted on its own earlier. "Deleted together" had been decided by equal timestamps, and the Windows clock is coarse enough that two deletes can share one. We fixed it with an explicit `deleted_with` field.
