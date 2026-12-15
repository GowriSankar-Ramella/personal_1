# M2 Plan: Data layer

## Goal
Lasting SQLite storage for everything the assistant remembers, with:
- safe structure changes
- a simple data-access interface
- documented links between records
- full-text search
- history and restore
- rules for two writers on one record
- rules for how long data is kept

## Decisions
- **SQLAlchemy ORM for tables, Alembic for structure changes.** The app upgrades the database automatically at start-up, after making a backup.
- **The rest of the app uses only the `Store`.** It passes in and gets back the pydantic records from `domain.py`. ORM rows never leave the data layer.
- **One transaction per `with open_store(...)` block.** Each transaction takes the write lock at its start (`BEGIN IMMEDIATE`). The database runs in WAL mode with `synchronous=FULL`, so a battery cut never leaves half a change.
- **Every change is versioned.** It increments a `version` counter and writes a history line with a full copy of the record. Restoring an old version adds a new version, so nothing is ever overwritten.
- **Two writers:** each update says which version it was based on.
  - If someone else changed *other* fields since then, the two changes are merged.
  - If they changed the *same* fields, the update is refused with a conflict.
  - Restoring an old version is never merged.
- **Deleting moves a record to the trash.** Children marked "cascade" go with it and come back with it. Other linked records stay.
- **Search uses SQLite FTS5.** It ignores accents, works with any script, and treats the user's input as plain words rather than search syntax.
- **Retention** has plain-language rules, a preview mode, and never deletes content the user wrote.

## Risks
- A migration losing or corrupting data. Mitigations: a backup before every upgrade, tests for upgrading and downgrading with real rows.
- SQLite ignoring foreign keys or dropping time zones by default. Both are handled explicitly (`PRAGMA foreign_keys`, the `UTCDateTime` type).
- "database is locked" errors when two writers collide. Handled with `BEGIN IMMEDIATE` and `busy_timeout`.
- The search index drifting from the data. It is updated in the same transaction as every write.
- Retention deleting something the user cared about. Mitigations: a preview, a 30-day trash, and rules that never touch notes or events.

## Assumptions
- One local process writes at a time; threads inside it share the engine.
- Data sizes are personal, in the thousands of records, so simple queries are enough.
- The seed file shapes are guessed from the guide. The importer is lenient and reports anything it skips.

## Done when
- [x] All record kinds round-trip, including time zones and odd text.
- [x] Upgrading keeps and converts existing data, and downgrading works.
- [x] Project and conversation delete, restore and purge follow the documented rules.
- [x] Search finds notes, tasks and messages, and never fails on odd input.
- [x] History restores an old version, including older-shaped copies.
- [x] Merge and conflict behaviour is tested, including two real threads.
- [x] Retention preview matches apply, and user content is never removed.
- [x] Tests use temporary folders only.
