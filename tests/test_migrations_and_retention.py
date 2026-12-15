"""Changing the database structure safely, and the data-keeping rules."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text

from assistant import retention
from assistant.db import current_revision, head_revision, init_db, make_engine, migrate
from assistant.domain import Conversation, Message, Note, Project, Task, TaskStatus, utc_now
from assistant.seed_import import SeedImporter
from assistant.store import open_store
from tests.conftest import MINI_SEED

IST = ZoneInfo("Asia/Kolkata")


# ---- migrations ---------------------------------------------------------------

def test_new_database_is_created_at_the_latest_structure(engine):
    assert current_revision(engine) == head_revision() == "0003_recurrence_idempotency_hooks"


def test_upgrade_keeps_and_converts_existing_data_then_downgrade_works(settings):
    """Marcus upgrades without reading release notes: yesterday's data is still there."""
    engine = make_engine(settings.db_file)
    migrate(engine, "0001_initial")                                # the "old release"
    with engine.begin() as conn:
        conn.execute(text(
            'INSERT INTO events (id, version, created_at, updated_at, title, start, "end", timezone) VALUES '
            "('holi', 1, 'x', 'x', 'Holi', '2026-03-03T18:30:00.000000+00:00', '2026-03-04T18:30:00.000000+00:00', 'Asia/Kolkata'),"
            "('sync', 1, 'x', 'x', 'Sync', '2026-03-04T04:00:00.000000+00:00', '2026-03-04T04:30:00.000000+00:00', 'Asia/Kolkata')"))
    engine.dispose()

    engine = init_db(settings)                                      # the "new release" starts
    with engine.connect() as conn:
        rows = dict(conn.execute(text("SELECT id, all_day FROM events")).fetchall())
    assert rows == {"holi": 1, "sync": 0}                           # data converted
    assert len(list(settings.backups_dir.glob("assistant-*-before-0003_recurrence_idempotency_hooks.db"))) == 1

    migrate(engine, "0001_initial", downgrade=True)                 # going back is possible
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM events")).scalar() == 2
    assert current_revision(engine) == "0001_initial"
    engine.dispose()


def test_upgrade_with_nothing_to_do_makes_no_backup(settings):
    init_db(settings).dispose()
    init_db(settings).dispose()
    assert list(settings.backups_dir.glob("*.db")) == []


# ---- retention --------------------------------------------------------------------

def test_rules_are_explained_with_the_users_numbers(settings):
    rules = retention.explain_rules(settings)
    assert any("30 days in the trash" in r for r in rules)
    assert any("never removed automatically" in r for r in rules)


def test_retention_removes_only_what_the_rules_say(engine, settings):
    with open_store(engine) as store:
        done = store.tasks.add(Task(title="finished", status=TaskStatus.DONE))
        open_task = store.tasks.add(Task(title="still open"))
        old_note = store.notes.add(Note(title="year-old scrap"))
        trashed = store.notes.add(Note(title="deleted note"))
        store.notes.delete(trashed.id)
        chat = store.conversations.add(Conversation(title="idle chat"))
        store.messages.add(Message(conversation_id=chat.id, role="user", content="hello"))

    a_year_and_more = utc_now() + timedelta(days=400)
    with open_store(engine) as store:
        report = retention.preview(store, settings, now=a_year_and_more)
        expected = {("tasks", done.id), ("notes", trashed.id), ("conversations", chat.id)}
        assert {(i.kind, i.id) for i in report.records} == expected
        retention.apply(store, settings, now=a_year_and_more)

    with open_store(engine) as store:
        assert store.tasks.get(open_task.id).title == "still open"       # open work is kept
        assert store.notes.get(old_note.id).title == "year-old scrap"     # user content is kept
        assert store.messages.list(include_deleted=True) == []            # went with the chat
        assert store.notes.history(trashed.id) == []


def test_trash_is_kept_for_trash_days(engine, settings):
    with open_store(engine) as store:
        note = store.notes.add(Note(title="oops"))
        store.notes.delete(note.id)
        assert retention.preview(store, settings, now=utc_now() + timedelta(days=29)).records == []
        assert len(retention.preview(store, settings, now=utc_now() + timedelta(days=31)).records) == 1


def test_preview_days_ahead_shows_what_will_expire_soon(engine, settings):
    with open_store(engine) as store:
        note = store.notes.add(Note(title="oops"))
        store.notes.delete(note.id)
        assert retention.preview(store, settings).records == []
        soon = retention.preview(store, settings, days_ahead=31)
        assert [i.label for i in soon.records] == ["oops"]


def test_old_versions_are_pruned_but_latest_is_kept(engine, settings):
    with open_store(engine) as store:
        note = store.notes.add(Note(title="v1"))
        for n in range(2, 5):
            note = store.notes.update(note.id, {"title": f"v{n}"}, expected_version=note.version)
    later = utc_now() + timedelta(days=400)
    with open_store(engine) as store:
        assert retention.preview(store, settings, now=later).old_versions == 3
        retention.apply(store, settings, now=later)
    with open_store(engine) as store:
        assert [h.version for h in store.notes.history(note.id)] == [4]
        assert store.notes.get(note.id).title == "v4"


def test_old_activity_folders_are_removed(settings):
    old = settings.runs_dir / "2020-01-01"
    old.mkdir(parents=True)
    (old / "x.jsonl").write_text("{}")
    (settings.runs_dir / "not-a-date").mkdir()
    engine = init_db(settings)
    with open_store(engine) as store:
        report = retention.apply(store, settings)
    engine.dispose()
    assert report.run_folders == ["2020-01-01"]
    assert not old.exists() and (settings.runs_dir / "not-a-date").exists()


# ---- seed import ------------------------------------------------------------------

def test_seed_import_loads_untidy_data_and_reports_bad_rows(engine, settings):
    with open_store(engine) as store:
        result = SeedImporter(store, MINI_SEED, settings.timezone).run()
    assert result.counts == {"projects": 2, "notes": 3, "tasks": 3, "events": 3,
                             "conversations": 1, "messages": 2}
    assert len(result.skipped) == 2                                   # empty title, end before start
    with open_store(engine) as store:
        holi = store.events.get("seed-e-002")
        assert holi.all_day and holi.local_start().hour == 0
        london = store.events.get("seed-e-003")
        assert london.start.utcoffset() == timedelta(0)               # 10:00 London = 10:00 UTC in March
        assert store.tasks.get("seed-t-002").status is TaskStatus.DONE
        assert store.notes.get("seed-n-002").tags == ["beacon", "report"]
        assert store.notes.get("seed-n-002").created_at.tzinfo is not None   # naive time got a zone
        assert store.tasks.history("seed-t-001")[0].actor == "seed-import"


def test_seed_import_twice_adds_nothing(engine, settings):
    with open_store(engine) as store:
        SeedImporter(store, MINI_SEED, settings.timezone).run()
    with open_store(engine) as store:
        assert SeedImporter(store, MINI_SEED, settings.timezone).run().counts == {}


@pytest.mark.skipif(not __import__("assistant.config").config.DEFAULT_SEED_DIR.exists(),
                    reason="real seed data not on this machine")
def test_real_seed_data_imports(engine, settings):
    with open_store(engine) as store:
        result = SeedImporter(store, settings.seed_dir, settings.timezone).run()
    print("imported", result.counts, "skipped", result.skipped)       # visible with pytest -s
    assert result.counts.get("notes", 0) > 0 and result.counts.get("conversations", 0) > 0
