"""The data-access layer: storing, linking, searching, history and conflicts."""
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from assistant.domain import Conversation, Event, Message, Note, Project, Task, TaskStatus
from assistant.repository import ConflictError, DataError, InvalidReferenceError, NotFoundError
from assistant.store import open_store, to_fts_query

IST = ZoneInfo("Asia/Kolkata")


def make(engine, repo_name, record):
    with open_store(engine) as store:
        return store.repo(repo_name).add(record)


# ---- storing --------------------------------------------------------------

def test_every_kind_round_trips(engine):
    with open_store(engine) as store:
        project = store.projects.add(Project(name="Alpha"))
        store.tasks.add(Task(title="Review risks", project_id=project.id))
        store.notes.add(Note(title="Plan", body="Kestrel", tags=["alpha"], project_id=project.id))
        conv = store.conversations.add(Conversation(title="Morning"))
        store.messages.add(Message(conversation_id=conv.id, role="user", content="hi"))
    with open_store(engine) as store:
        assert store.projects.get(project.id).name == "Alpha"
        assert store.tasks.list(project_id=project.id)[0].status is TaskStatus.OPEN
        assert store.notes.list()[0].tags == ["alpha"]
        assert store.messages.list(conversation_id=conv.id)[0].content == "hi"


def test_time_zones_survive_storage(engine):
    """Late-night flight: stored in UTC, read back as the same instant, zone kept."""
    flight = Event(title="BLR → DEL", start=datetime(2026, 3, 6, 23, 30, tzinfo=IST),
                   end=datetime(2026, 3, 7, 1, 15, tzinfo=IST), timezone="Asia/Kolkata")
    make(engine, "events", flight)
    with open_store(engine) as store:
        loaded = store.events.get(flight.id)
    assert loaded.start == flight.start and loaded.end == flight.end
    assert loaded.local_end().strftime("%Y-%m-%d %H:%M") == "2026-03-07 01:15"


def test_odd_characters_and_long_text_are_stored_exactly(engine):
    text = "café 🛫 केरल مرحبا ​'quotes' \"double\" -- ; DROP TABLE notes; " * 2000
    note = make(engine, "notes", Note(title="paste", body=text))
    with open_store(engine) as store:
        assert store.notes.get(note.id).body == text


def test_an_error_inside_a_transaction_saves_nothing(engine):
    """Like the battery dying mid-operation: a half-finished change never lands."""
    with pytest.raises(RuntimeError):
        with open_store(engine) as store:
            store.notes.add(Note(title="first"))
            store.notes.add(Note(title="second"))
            raise RuntimeError("power cut")
    with open_store(engine) as store:
        assert store.notes.list() == []


def test_links_must_point_to_real_records(engine):
    with pytest.raises(InvalidReferenceError):
        make(engine, "tasks", Task(title="orphan", project_id="no-such-project"))
    with pytest.raises(InvalidReferenceError):
        make(engine, "messages", Message(conversation_id="nope", role="user", content="x"))


def test_duplicate_id_is_refused(engine):
    note = make(engine, "notes", Note(title="a"))
    with pytest.raises(DataError, match="already exists"):
        make(engine, "notes", Note(id=note.id, title="b"))


def test_wrong_record_type_and_protected_fields_are_refused(engine):
    with open_store(engine) as store:
        with pytest.raises(TypeError):
            store.notes.add(Task(title="not a note"))
        note = store.notes.add(Note(title="a"))
        with pytest.raises(ValueError, match="version"):
            store.notes.update(note.id, {"version": 99}, expected_version=1)


# ---- relationship rules ----------------------------------------------------

def setup_project(engine):
    with open_store(engine) as store:
        p = store.projects.add(Project(name="Old project"))
        keep = store.tasks.add(Task(title="part of project", project_id=p.id))
        earlier = store.tasks.add(Task(title="deleted earlier", project_id=p.id))
        store.tasks.delete(earlier.id)
        note = store.notes.add(Note(title="project note", project_id=p.id))
        event = store.events.add(Event(title="kickoff", project_id=p.id,
                                       start=datetime(2026, 3, 2, 10, tzinfo=IST),
                                       end=datetime(2026, 3, 2, 11, tzinfo=IST)))
    return p, keep, earlier, note, event


def test_deleting_a_project_trashes_its_tasks_but_keeps_notes_and_events(engine):
    p, task, _, note, event = setup_project(engine)
    with open_store(engine) as store:
        store.projects.delete(p.id)
    with open_store(engine) as store:
        assert store.tasks.list(project_id=p.id) == []                 # tasks went with it
        assert store.notes.get(note.id).project_id == p.id             # notes stay, still linked
        assert store.events.get(event.id).title == "kickoff"
        assert store.search("part of project") == []                   # trash is not searchable


def test_restoring_a_project_brings_back_only_what_was_deleted_with_it(engine):
    p, task, earlier, _, _ = setup_project(engine)
    with open_store(engine) as store:
        store.projects.delete(p.id)
        store.projects.undelete(p.id)
    with open_store(engine) as store:
        assert [t.id for t in store.tasks.list(project_id=p.id)] == [task.id]
        assert store.tasks.get(earlier.id, include_deleted=True).deleted_at is not None


def test_cannot_restore_a_task_while_its_project_is_in_the_trash(engine):
    p, task, _, _, _ = setup_project(engine)
    with open_store(engine) as store:
        store.projects.delete(p.id)
    with open_store(engine) as store:
        with pytest.raises(InvalidReferenceError, match="restore it first"):
            store.tasks.undelete(task.id)


def test_purging_a_project_removes_tasks_and_unlinks_notes(engine):
    p, task, _, note, event = setup_project(engine)
    with open_store(engine) as store:
        store.projects.delete(p.id)
        store.projects.purge(p.id)
    with open_store(engine) as store:
        with pytest.raises(NotFoundError):
            store.tasks.get(task.id, include_deleted=True)
        assert store.tasks.history(task.id) == []                      # history goes too
        assert store.notes.get(note.id).project_id is None
        assert store.events.get(event.id).project_id is None
        assert store.notes.history(note.id)[-1].action == "unlink"


def test_deleting_a_conversation_hides_its_messages(engine):
    with open_store(engine) as store:
        conv = store.conversations.add(Conversation(title="Chat"))
        store.messages.add(Message(conversation_id=conv.id, role="user", content="secret plan"))
        store.conversations.delete(conv.id)
        assert store.search("secret") == []
        store.conversations.undelete(conv.id)
        assert len(store.search("secret")) == 1


# ---- full-text search ------------------------------------------------------

def test_search_across_notes_tasks_and_messages(engine):
    with open_store(engine) as store:
        store.notes.add(Note(title="Budget notes", body="Alpha budget is 40k USD"))
        store.tasks.add(Task(title="Approve budget"))
        conv = store.conversations.add(Conversation(title="Chat"))
        store.messages.add(Message(conversation_id=conv.id, role="user", content="what about the budget?"))
        store.notes.add(Note(title="Unrelated", body="lunch"))
        hits = store.search("budget")
        assert {h.kind for h in hits} == {"notes", "tasks", "messages"}
        assert hits[0].title in ("Budget notes", "Approve budget")    # title matches rank first
        assert "[budget]" in hits[0].snippet.lower() or "[Budget]" in hits[0].snippet
        assert [h.kind for h in store.search("budget", kinds=["tasks"])] == ["tasks"]


def test_search_ignores_accents_and_handles_any_script(engine):
    with open_store(engine) as store:
        store.notes.add(Note(title="Trip", body="café at Fort Kochi; केरल यात्रा"))
        assert len(store.search("cafe")) == 1
        assert len(store.search("केरल")) == 1
        assert len(store.search("koch")) == 1                            # prefix match


@pytest.mark.parametrize("weird", ['"', "(", "AND", "report)", "a:b", "*", "—", "", "   ", "NEAR(x y)"])
def test_search_never_fails_on_odd_input(engine, weird):
    with open_store(engine) as store:
        store.notes.add(Note(title="report", body="x"))
        store.search(weird)                                             # no exception


def test_fts_query_quotes_every_word():
    assert to_fts_query('report (final') == '"report"* "(final"*'
    assert to_fts_query('say "hi"') == '"say"* """hi"""*'
    assert to_fts_query("— !!") == ""


def test_search_follows_edits(engine):
    note = make(engine, "notes", Note(title="Draft", body="old words"))
    with open_store(engine) as store:
        store.notes.update(note.id, {"body": "new words"}, expected_version=1)
        assert store.search("old") == [] and len(store.search("new")) == 1


# ---- change history and restore ----------------------------------------------

def test_history_records_every_change_and_restores_an_old_version(engine):
    note = make(engine, "notes", Note(title="Idea", body="first version: useful thought"))
    with open_store(engine) as store:
        v2 = store.notes.update(note.id, {"body": "rewritten"}, expected_version=1)
        v3 = store.notes.update(note.id, {"title": "Idea (edited)"}, expected_version=v2.version)
        assert [h.action for h in store.notes.history(note.id)] == ["create", "update", "update"]
        assert store.notes.get_version(note.id, 1).body == "first version: useful thought"
        restored = store.notes.restore_version(note.id, 1, expected_version=v3.version)
    assert restored.version == 4                                         # restoring adds a version
    assert (restored.title, restored.body) == ("Idea", "first version: useful thought")
    with open_store(engine) as store:
        assert store.notes.history(note.id)[-1].action == "restore:v1"


def test_old_shaped_history_still_opens(engine):
    """A history copy saved before notes had 'body' is upgraded when read."""
    from assistant.models import HistoryRow
    note = make(engine, "notes", Note(title="Day one"))
    with open_store(engine) as store:
        store.session.add(HistoryRow(kind="notes", entity_id=note.id, version=0, action="create",
                                     changed_fields=[], actor="release-1", at=note.created_at,
                                     snapshot={"id": note.id, "schema_version": 1, "title": "Day one",
                                               "text": "release 1 text",
                                               "created_at": "2026-01-01T00:00:00+00:00",
                                               "updated_at": "2026-01-01T00:00:00+00:00"}))
        assert store.notes.get_version(note.id, 0).body == "release 1 text"


def test_no_change_means_no_new_version(engine):
    note = make(engine, "notes", Note(title="same"))
    with open_store(engine) as store:
        assert store.notes.update(note.id, {"title": "same"}, expected_version=1).version == 1


# ---- two writers on one record ---------------------------------------------------

def test_stale_writer_changing_other_fields_is_merged(engine):
    note = make(engine, "notes", Note(title="T", body="B"))
    with open_store(engine) as store:
        store.notes.update(note.id, {"title": "T2"}, expected_version=1)          # interactive edit
    with open_store(engine) as store:
        merged = store.notes.update(note.id, {"body": "B2"}, expected_version=1)  # background job, read v1
    assert (merged.title, merged.body, merged.version) == ("T2", "B2", 3)


def test_stale_writer_changing_the_same_field_is_rejected(engine):
    note = make(engine, "notes", Note(title="T", body="B"))
    with open_store(engine) as store:
        store.notes.update(note.id, {"body": "phone edit"}, expected_version=1)
    with pytest.raises(ConflictError) as err:
        with open_store(engine) as store:
            store.notes.update(note.id, {"body": "laptop edit"}, expected_version=1)
    assert err.value.fields == {"body"} and err.value.current_version == 2
    with open_store(engine) as store:
        assert store.notes.get(note.id).body == "phone edit"                     # nothing overwritten


def test_two_threads_writing_at_the_same_moment(engine):
    """A background job and a request hit the same task at once: both land, merged."""
    task = make(engine, "tasks", Task(title="Report"))
    barrier = threading.Barrier(2)
    errors = []

    def writer(changes):
        try:
            barrier.wait()
            with open_store(engine) as store:
                store.tasks.update(task.id, changes, expected_version=1)
        except Exception as err:  # pragma: no cover - reported below
            errors.append(err)

    threads = [threading.Thread(target=writer, args=(c,)) for c in ({"status": "done"}, {"notes": "sent"})]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    with open_store(engine) as store:
        final = store.tasks.get(task.id)
    assert (final.status, final.notes, final.version) == (TaskStatus.DONE, "sent", 3)
