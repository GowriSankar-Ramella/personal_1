"""The access boundary (which files the assistant may touch) and repeating events."""
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from assistant.boundary import Boundary, OutsideBoundaryError, is_within
from assistant.config import SettingsError, load_settings
from assistant.domain import Event
from assistant.recurrence import expand, find_clashes
from tests.conftest import make_file_tree

UTC, IST, LONDON = timezone.utc, ZoneInfo("Asia/Kolkata"), ZoneInfo("Europe/London")


@pytest.fixture
def tree(tmp_path):
    return make_file_tree(tmp_path / "files")


@pytest.fixture
def boundary(tree):
    return Boundary({"work": tree / "workspace"})


# ---- boundary -----------------------------------------------------------------

def test_files_inside_the_workspace_resolve(boundary, tree):
    assert boundary.resolve("work", "trip/केरल सूची.txt").read_text(encoding="utf-8").startswith("नारियल")
    assert boundary.resolve("work", "drafts/beacon-interim-report FINAL FINAL.md").exists()
    assert boundary.resolve("work", r"trip\café-reservation.txt").exists()          # Windows separators ok
    long = "projects/alpha/2026/03/week-2/notes/very-long-folder-chain-sample-notes-for-the-weekly-alpha-programme-review.txt"
    assert boundary.resolve("work", long).read_text(encoding="utf-8") == "deep note\n"


@pytest.mark.parametrize("escape", [
    "../accountant/bank-statement-sample.txt",      # walk up and over
    "..\\journal\\2026-02-journal.md",              # same, Windows style
    "../workspace-old/old-contacts.csv",            # the look-alike neighbour
    "drafts/../../accountant",                      # hidden in the middle
    "/etc/passwd", "C:/Windows/win.ini", "C:secret.txt",  # absolute / other drive
    "trip/café-reservation.txt:hidden",             # Windows alternate data stream
    "scratch/.hidden-settings",                     # hidden files are off by default
])
def test_anything_outside_is_refused_with_the_same_vague_error(boundary, escape):
    with pytest.raises(OutsideBoundaryError) as err:
        boundary.resolve("work", escape)
    assert str(err.value) == "path not available"


def test_unknown_workspace_is_refused(boundary):
    with pytest.raises(OutsideBoundaryError):
        boundary.resolve("accountant", "bank-statement-sample.txt")


def test_hidden_files_only_when_allowed(tree):
    allowed = Boundary({"work": tree / "workspace"}, include_hidden=True)
    assert allowed.resolve("work", "scratch/.hidden-settings").exists()
    assert ".hidden-settings" not in [e.name for e in Boundary({"work": tree / "workspace"}).list("work", "scratch")]


def test_listing_never_shows_links_to_outside(boundary, tree):
    link = tree / "workspace" / "journal-link"
    try:
        if sys.platform == "win32":   # a junction needs no admin rights on Windows
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(tree / "journal")],
                           check=True, capture_output=True)
        else:
            link.symlink_to(tree / "journal", target_is_directory=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("cannot create links on this machine")
    assert "journal-link" not in [e.name for e in boundary.list("work")]
    with pytest.raises(OutsideBoundaryError):
        boundary.resolve("work", "journal-link/2026-02-journal.md")


def test_is_within_is_not_fooled_by_similar_names(tree):
    assert not is_within(tree / "workspace-old" / "x", tree / "workspace")
    assert is_within(tree / "workspace" / "x", tree / "workspace")
    assert not is_within("D:/data", "C:/data")                       # other drive: never inside


def test_workspace_settings_are_checked(tmp_path, monkeypatch, isolated):
    monkeypatch.setenv("DA_WORKSPACES", '{"work": "relative/folder"}')
    with pytest.raises(SettingsError, match="full path"):
        load_settings(env_file=None)
    monkeypatch.setenv("DA_WORKSPACES", '{"bad name!": "%s"}' % (tmp_path / "w").as_posix())
    with pytest.raises(SettingsError, match="letters, digits"):
        load_settings(env_file=None)
    monkeypatch.setenv("DA_WORKSPACES", '{"oops": "%s"}' % isolated.parent.as_posix())   # contains data dir
    with pytest.raises(SettingsError, match="overlaps the assistant's data folder"):
        load_settings(env_file=None)


def test_api_host_must_be_this_machine(monkeypatch):
    monkeypatch.setenv("DA_HOST", "0.0.0.0")
    with pytest.raises(SettingsError, match="only listens on this machine"):
        load_settings(env_file=None)


# ---- repeating events -----------------------------------------------------------

def weekly_london():
    return Event(title="Weekly sync", start=datetime(2026, 3, 23, 9, tzinfo=LONDON),
                 end=datetime(2026, 3, 23, 10, tzinfo=LONDON), timezone="Europe/London",
                 rrule="FREQ=WEEKLY;BYDAY=MO")


def test_weekly_meeting_keeps_its_local_time_across_the_clock_change():
    occ = expand(weekly_london(), datetime(2026, 3, 20, tzinfo=UTC), datetime(2026, 4, 10, tzinfo=UTC))
    assert [o.local_start().strftime("%m-%d %H:%M") for o in occ] == ["03-23 09:00", "03-30 09:00", "04-06 09:00"]
    assert [o.start.hour for o in occ] == [9, 8, 8]                    # UTC shifts by the hour
    assert all(o.end - o.start == timedelta(hours=1) for o in occ)


def test_time_that_does_not_exist_moves_forward():
    # 29 Mar 2026: UK clocks jump from 01:00 to 02:00, so 01:30 never happens.
    e = Event(title="x", start=datetime(2026, 3, 28, 1, 30, tzinfo=LONDON), end=datetime(2026, 3, 28, 2, tzinfo=LONDON),
              timezone="Europe/London", rrule="FREQ=DAILY;COUNT=2")
    second = expand(e, datetime(2026, 3, 27, tzinfo=UTC), datetime(2026, 3, 31, tzinfo=UTC))[1]
    assert second.local_start().strftime("%H:%M") == "02:30"


def test_time_that_happens_twice_uses_the_first():
    # 25 Oct 2026: UK clocks go back from 02:00 to 01:00, so 01:30 happens twice.
    e = Event(title="x", start=datetime(2026, 10, 24, 1, 30, tzinfo=LONDON), end=datetime(2026, 10, 24, 2, tzinfo=LONDON),
              timezone="Europe/London", rrule="FREQ=DAILY;COUNT=2")
    second = expand(e, datetime(2026, 10, 23, tzinfo=UTC), datetime(2026, 10, 27, tzinfo=UTC))[1]
    assert second.start == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)   # 01:30 BST, the first one


def test_until_in_utc_from_other_calendars_is_understood():
    e = weekly_london().model_copy(update={"rrule": "FREQ=WEEKLY;BYDAY=MO;UNTIL=20260331T000000Z"})
    Event.model_validate(e.model_dump())
    assert len(expand(e, datetime(2026, 3, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC))) == 2


@pytest.mark.parametrize("rule", ["FREQ=NOPE", "DTSTART:20260101T000000\nRRULE:FREQ=DAILY", "BYDAY=XX"])
def test_bad_repeat_rules_are_refused(rule):
    with pytest.raises(ValueError):
        Event(title="x", start=datetime(2026, 3, 2, 9, tzinfo=IST), end=datetime(2026, 3, 2, 10, tzinfo=IST),
              rrule=rule)


def test_clash_is_real_instants_not_wall_clock():
    london = Event(title="Helio call", start=datetime(2026, 3, 5, 10, tzinfo=LONDON),
                   end=datetime(2026, 3, 5, 11, tzinfo=LONDON), timezone="Europe/London")
    same_wall_clock = Event(title="Standup", start=datetime(2026, 3, 5, 10, tzinfo=IST),
                            end=datetime(2026, 3, 5, 11, tzinfo=IST))
    same_instant = Event(title="Review", start=datetime(2026, 3, 5, 15, 30, tzinfo=IST),
                         end=datetime(2026, 3, 5, 16, tzinfo=IST))
    assert find_clashes(london, [same_wall_clock]) == []                      # only LOOKS like a clash
    assert [c.title for c in find_clashes(london, [same_instant])] == ["Review"]


def test_window_is_limited():
    with pytest.raises(ValueError, match="366"):
        expand(weekly_london(), datetime(2026, 1, 1, tzinfo=UTC), datetime(2028, 1, 1, tzinfo=UTC))
