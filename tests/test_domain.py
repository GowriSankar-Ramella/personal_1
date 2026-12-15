import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from assistant.domain import Event, Message, Note, Task, TaskStatus, load_record
from tests.conftest import MINI_SEED

IST = ZoneInfo("Asia/Kolkata")


def test_late_night_flight_that_lands_after_midnight():
    flight = Event(title="BLR → DEL", start=datetime(2026, 3, 6, 23, 30, tzinfo=IST),
                   end=datetime(2026, 3, 7, 1, 15, tzinfo=IST))
    assert flight.end - flight.start == timedelta(hours=1, minutes=45)
    assert flight.local_end().date() > flight.local_start().date()


def test_flight_across_time_zones_compares_real_instants():
    # Leaves Bengaluru 23:30 IST, lands Dubai 01:45 local (UTC+4): a 4h45m flight.
    flight = Event(title="BLR → DXB", start=datetime(2026, 3, 6, 23, 30, tzinfo=IST),
                   end=datetime(2026, 3, 7, 1, 45, tzinfo=ZoneInfo("Asia/Dubai")))
    assert flight.end - flight.start == timedelta(hours=3, minutes=45)


def test_time_without_zone_is_rejected():
    with pytest.raises(ValidationError, match="timezone"):
        Event(title="x", start=datetime(2026, 3, 6, 9), end=datetime(2026, 3, 6, 10))


def test_event_must_end_after_it_starts():
    with pytest.raises(ValidationError, match="end must be after"):
        Event(title="x", start=datetime(2026, 3, 6, 10, tzinfo=IST), end=datetime(2026, 3, 6, 9, tzinfo=IST))


def test_unknown_event_timezone_is_rejected():
    with pytest.raises(ValidationError):
        Event(title="x", timezone="Mars/Olympus", start=datetime(2026, 3, 6, 9, tzinfo=IST),
              end=datetime(2026, 3, 6, 10, tzinfo=IST))


def test_odd_characters_survive_save_and_load_exactly():
    lines = (MINI_SEED / "samples" / "text-snippets-mixed.txt").read_text(encoding="utf-8").splitlines()
    for line in lines:
        note = Note(title="snippet", body=line)
        stored = note.model_dump_json()                       # what we would save
        assert Note.model_validate(json.loads(stored)).body == line


def test_long_pasted_message_is_accepted_but_has_a_limit():
    long_text = ("Ünïcödé ✓ नमस्ते " * 10_000)[:150_000]
    assert Message(conversation_id="c1", role="user", content=long_text).content == long_text
    with pytest.raises(ValidationError):
        Message(conversation_id="c1", role="user", content="x" * 200_001)


def test_note_saved_by_release_one_still_opens():
    old = json.loads((MINI_SEED / "notes" / "note-v1.json").read_text(encoding="utf-8"))
    note = load_record(Note, old)
    assert note.schema_version == Note.SCHEMA_VERSION == 2
    assert note.body == "Saved by release 1, when notes used 'text'."
    assert note.tags == [] and note.id == "n-first-day"


def test_data_from_a_newer_release_gives_a_clear_error():
    with pytest.raises(ValueError, match="newer version"):
        load_record(Note, {"title": "x", "schema_version": 99})


def test_new_records_get_ids_and_current_version():
    a, b = Task(title="Book cab"), Task(title="Book cab")
    assert a.id != b.id
    assert a.status is TaskStatus.OPEN and a.schema_version == 1
    assert a.created_at.tzinfo is not None
