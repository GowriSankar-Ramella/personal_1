"""The job queue, worker, scheduler, cache and feed, without the HTTP layer.

Time is passed in explicitly ("now"), so retries, schedules, clock changes and
"the laptop was shut all weekend" are tested in milliseconds, deterministically.
Dates are in the future (2030) so jobs queued "now" are already due.
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text

from assistant.config import ensure_data_dirs, init_settings, save_config_value
from assistant.db import init_db
from assistant.jobs import JobKind, PermanentJobError, backoff, register
from assistant.observability import Observer, obs
from assistant.services import AppContext

UTC = timezone.utc
T0 = datetime(2030, 3, 29, 9, 0, tzinfo=UTC)          # a Friday; UK clocks go forward on Sun 31 March 2030
ran: list[str] = []


def _record(job):
    ran.append(job.payload.get("name", "?"))
    return {"ok": True}


def _always_fails(job):
    raise ConnectionError("the other side did not answer")


def _bad_input(job):
    raise PermanentJobError("the file is not what it claims to be")


def _cancellable(job):
    for i in range(1, 100):
        if i == 3:
            job.app.queue.cancel(job.info.id)               # the user presses "cancel" meanwhile
        job.progress(i, 100)
    return {"finished": True}


for kind in (JobKind("test.record", _record), JobKind("test.flaky", _always_fails),
             JobKind("test.bad", _bad_input), JobKind("test.cancellable", _cancellable)):
    register(kind)


def make_app():
    manager = init_settings(env_file=None)
    settings = manager.current
    ensure_data_dirs(settings)
    obs.configure(settings.runs_dir)
    return AppContext(manager, init_db(settings))


@pytest.fixture
def app(isolated, monkeypatch):
    monkeypatch.setenv("DA_JOB_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("DA_JOB_RETRY_BASE_SECONDS", "10")
    ran.clear()
    ctx = make_app()
    save_config_value(ctx.settings, "timezone", "Europe/London")   # in config.json, so it can change later
    yield ctx
    ctx.stop_background()
    ctx.engine.dispose()


def enqueue(app, kind, payload=None, **options):
    with app.unit_of_work() as svc:
        return app.queue.enqueue(svc.store.session, kind, payload or {}, **options).id


# ---- the queue ------------------------------------------------------------------------

def test_jobs_survive_a_restart(app):
    enqueue(app, "test.record", {"name": "before restart"})
    app.engine.dispose()                                   # the app stops...
    restarted = make_app()                                 # ...and starts again on the same database
    assert restarted.worker.run_until_idle(T0) == 1
    assert ran == ["before restart"]
    restarted.engine.dispose()


def test_higher_priority_first_then_order_of_arrival(app):
    enqueue(app, "test.record", {"name": "housekeeping"}, priority=1)
    enqueue(app, "test.record", {"name": "first normal"})
    enqueue(app, "test.record", {"name": "user is waiting"}, priority=9)
    enqueue(app, "test.record", {"name": "second normal"})
    app.worker.run_until_idle(T0)
    assert ran == ["user is waiting", "first normal", "second normal", "housekeeping"]


def test_failures_are_retried_after_growing_waits_then_the_job_is_dead(app):
    assert [backoff(n, 10, 900) for n in (1, 2, 3, 4, 8)] == [10, 20, 40, 80, 900]
    job_id = enqueue(app, "test.flaky")
    seen = app.feed.recent({"jobs"})[-1]["seq"]
    app.worker.run_until_idle(T0)
    job = app.queue.get(job_id)
    assert job["status"] == "queued" and job["run_at"] == T0 + timedelta(seconds=10)
    assert "attempt 1 of 3 failed" in job["reason"] and "retrying in 10s" in job["reason"]

    assert app.worker.run_until_idle(T0 + timedelta(seconds=9)) == 0          # not yet
    app.worker.run_until_idle(T0 + timedelta(seconds=10))                     # attempt 2 -> wait 20s
    assert app.queue.get(job_id)["run_at"] == T0 + timedelta(seconds=30)
    app.worker.run_until_idle(T0 + timedelta(seconds=30))                     # attempt 3: gives up
    job = app.queue.get(job_id)
    assert job["status"] == "dead" and job["attempts"] == 3
    assert "gave up after 3 attempts" in job["reason"] and "ConnectionError" in job["last_error"]
    assert any(u["data"]["status"] == "dead" for u in app.feed.recent({"jobs"}, since=seen))
    # the user fixes the cause and retries it by hand
    assert app.queue.retry(job_id)["status"] == "queued"


def test_a_permanent_error_is_not_retried(app):
    job_id = enqueue(app, "test.bad")
    app.worker.run_until_idle(T0)
    job = app.queue.get(job_id)
    assert job["status"] == "dead" and job["attempts"] == 1
    assert job["reason"].startswith("gave up: PermanentJobError")


def test_a_job_interrupted_by_a_crash_runs_again(app):
    job_id = enqueue(app, "test.record", {"name": "interrupted"})
    claimed = app.queue.claim(T0)                          # a worker took it... and the app died
    assert claimed.id == job_id and app.queue.get(job_id)["status"] == "running"
    assert app.queue.recover(T0 + timedelta(seconds=30)) == 0                 # lease still valid
    assert app.queue.recover(T0 + timedelta(minutes=2)) == 1                  # lease ran out
    job = app.queue.get(job_id)
    assert job["status"] == "queued" and "interrupted" in job["reason"]
    app.worker.run_until_idle(T0 + timedelta(minutes=2))
    assert ran == ["interrupted"] and app.queue.get(job_id)["status"] == "done"


def test_cancel_a_waiting_job_and_a_running_one(app):
    waiting = enqueue(app, "test.record", {"name": "never"}, run_at=T0 + timedelta(hours=1))
    assert app.queue.cancel(waiting)["status"] == "cancelled"
    running = enqueue(app, "test.cancellable")
    app.worker.run_until_idle(T0 + timedelta(hours=2))
    job = app.queue.get(running)
    assert job["status"] == "cancelled" and job["result"] is None
    assert ran == []


def test_the_same_work_is_not_queued_twice(app):
    first = enqueue(app, "test.record", {"name": "a"}, dedupe_key="import:seed")
    second = enqueue(app, "test.record", {"name": "a"}, dedupe_key="import:seed")
    assert first == second
    app.worker.run_until_idle(T0)
    assert enqueue(app, "test.record", {"name": "b"}, dedupe_key="import:seed") != first   # done: a new run is fine


def test_a_paused_kind_waits_until_resumed_without_restart(app):
    enqueue(app, "reminder", {"text": "stretch", "due": T0.isoformat()})
    save_config_value(app.settings, "paused_job_kinds", ["reminder"])
    assert app.worker.run_until_idle(T0) == 0
    save_config_value(app.settings, "paused_job_kinds", [])
    assert app.worker.run_until_idle(T0) == 1


def test_every_step_of_a_job_is_recorded_in_the_observability_system(app):
    job_id = enqueue(app, "test.flaky")
    app.worker.run_until_idle(T0)
    run_id = app.queue.get(job_id)["run_id"]
    entries = Observer.read_run(obs.find_run(run_id))
    start = next(e for e in entries if e["event"] == "job.start")
    assert start["details"]["job_id"] == job_id and "waited_ms" in start["details"]
    assert {"job.retry", "job.failed"} <= {e["event"] for e in entries}
    assert all(e["run_id"] == run_id for e in entries)


def test_the_limiter_counts_per_kind_and_in_total(app):
    limiter = app.limiter
    limiter.started("import.seed")
    assert "import.seed" in limiter.full_kinds() and limiter.has_room()      # 1 import at a time, 2 in total
    limiter.started("reminder")
    assert not limiter.has_room()
    save_config_value(app.settings, "max_background_jobs", 3)                # changed while running
    assert limiter.has_room()
    limiter.finished("import.seed")
    assert limiter.snapshot()["running"] == {"reminder": 1}


# ---- schedules ----------------------------------------------------------------------------

def test_daily_job_keeps_its_wall_clock_time_across_the_clock_change(app):
    s = app.scheduler.create("daily_briefing", "Morning briefing", datetime(2030, 3, 29, 7, 0),
                             "Europe/London", "FREQ=DAILY", now=T0 - timedelta(days=1))
    row = _row(app, s["id"])
    times = app.scheduler.occurrences(row, T0 - timedelta(days=1), T0 + timedelta(days=3))
    assert [t.astimezone(UTC).strftime("%d %H:%M") for t in times] == ["29 07:00", "30 07:00", "31 06:00", "01 06:00"]
    assert {t.astimezone(ZoneInfo("Europe/London")).strftime("%H:%M") for t in times} == {"07:00"}


def test_a_time_that_does_not_exist_moves_forward(app):
    s = app.scheduler.create("reminder", "Night owl", datetime(2030, 3, 31, 1, 30), "Europe/London",
                             now=T0)       # 01:30 does not exist that night (01:00 -> 02:00)
    assert s["next_run_local"].startswith("2030-03-31T02:30")


def test_local_schedules_follow_the_user_when_they_travel(app):
    s = app.scheduler.create("reminder", "Pills", datetime(2030, 4, 2, 8, 0), "local", "FREQ=DAILY", now=T0)
    assert s["next_run_local"] == "2030-04-02T08:00:00+01:00"                # London (summer time)
    save_config_value(app.settings, "timezone", "Asia/Kolkata")               # she flew to India
    again = app.scheduler.describe(_row(app, s["id"]), T0)
    assert again["next_run_local"] == "2030-04-02T08:00:00+05:30"           # still 08:00 where she is


def test_one_off_reminder_fires_once_and_past_times_are_refused(app):
    with pytest.raises(Exception, match="already passed"):
        app.scheduler.create("reminder", "Too late", datetime(2030, 3, 29, 8, 0), "Europe/London", now=T0)
    s = app.scheduler.create("reminder", "Call Ravi", datetime(2030, 3, 29, 9, 30), "Europe/London",
                             payload={"text": "Call Ravi"}, now=T0)
    app.worker.run_until_idle(T0 + timedelta(minutes=31))
    app.worker.run_until_idle(T0 + timedelta(days=1))
    runs = app.queue.list(schedule_id=s["id"])
    assert len(runs) == 1 and runs[0]["status"] == "done" and runs[0]["result"]["text"] == "Call Ravi"
    assert app.scheduler.get(s["id"])["enabled"] is False


def test_work_missed_over_a_weekend_runs_late_merges_or_is_dropped(app):
    friday = datetime(2030, 3, 22, 18, 0, tzinfo=UTC)
    reminder = app.scheduler.create("reminder", "Stand-up notes", datetime(2030, 3, 23, 7, 0), "local",
                                    "FREQ=DAILY", {"text": "write stand-up notes"}, now=friday)
    briefing = app.scheduler.create("daily_briefing", "Morning", datetime(2030, 3, 23, 7, 0), "local",
                                    "FREQ=DAILY", now=friday)
    alerts = app.scheduler.create("event_alerts", "Alerts", datetime(2030, 3, 22, 0, 0), "local",
                                  "FREQ=MINUTELY;INTERVAL=5", {"every_minutes": 5, "lead_minutes": 15},
                                  now=friday)
    monday = datetime(2030, 3, 25, 9, 0, tzinfo=UTC)          # the laptop is opened at 09:00
    app.worker.run_until_idle(monday)

    late = app.queue.list(schedule_id=reminder["id"])
    assert len(late) == 3 and all(j["status"] == "done" for j in late)                     # Sat, Sun, Mon
    assert all(j["result"]["late_by_minutes"] >= 120 for j in late)
    assert all(j["reason"].startswith("running late") for j in app.queue.list(schedule_id=reminder["id"]))

    merged = app.queue.list(schedule_id=briefing["id"])
    assert len(merged) == 1 and "merged into one run" in merged[0]["reason"]
    assert merged[0]["result"]["missed_days"] == ["2030-03-23", "2030-03-24"]
    assert merged[0]["result"]["date"] == "2030-03-25"

    alert_jobs = app.queue.list(schedule_id=alerts["id"])
    dropped = [j for j in alert_jobs if j["status"] == "dropped"]
    assert len(dropped) == 1                                     # one record for the whole weekend
    assert dropped[0]["payload"]["count"] > 700 and "only noise" in dropped[0]["reason"]
    on_time = [j for j in alert_jobs if j["status"] == "done"]   # 08:50, 08:55, 09:00: within the grace period
    assert len(on_time) == 3 and all(j["reason"] == "" for j in on_time)

    # back to normal: the next on-time run is just a normal run
    app.worker.run_until_idle(monday + timedelta(minutes=5))
    newest = app.queue.list(schedule_id=alerts["id"])[0]
    assert newest["status"] == "done" and newest["reason"] == ""


def test_schedules_and_their_history_survive_a_restart(app):
    s = app.scheduler.create("reminder", "Water", datetime(2030, 3, 29, 10, 0), "local", "FREQ=HOURLY",
                             {"text": "drink water"}, now=T0)
    app.worker.run_until_idle(T0 + timedelta(hours=1, minutes=1))
    app.engine.dispose()
    restarted = make_app()
    restarted.worker.run_until_idle(T0 + timedelta(hours=2, minutes=1))
    assert len(restarted.queue.list(schedule_id=s["id"])) == 2                 # 10:00 and 11:00, once each
    restarted.engine.dispose()


def test_event_alerts_tell_each_event_once(app):
    with app.unit_of_work() as svc:
        svc.calendar.create("Dentist", T0 + timedelta(minutes=17), T0 + timedelta(minutes=47), "Europe/London")
    app.scheduler.create("event_alerts", "Alerts", datetime(2030, 3, 29, 0, 0), "local",
                         "FREQ=MINUTELY;INTERVAL=5", {"every_minutes": 5, "lead_minutes": 15},
                         now=T0 - timedelta(minutes=1))
    for minutes in (0, 5, 10):
        app.worker.run_until_idle(T0 + timedelta(minutes=minutes))
    alerts = app.feed.recent({"alerts"})
    assert [a["data"]["title"] for a in alerts] == ["Dentist"]


# ---- cache -------------------------------------------------------------------------------

def test_cached_calendar_is_never_out_of_date(app):
    window = (T0, T0 + timedelta(days=30))
    with app.unit_of_work() as svc:
        event, _ = svc.calendar.create("Yoga", T0 + timedelta(hours=1), T0 + timedelta(hours=2),
                                       "Europe/London", rrule="FREQ=DAILY")
    with app.unit_of_work() as svc:
        first = svc.calendar.occurrences(*window)
    with app.unit_of_work() as svc:
        assert svc.calendar.occurrences(*window) == first
    assert app.cache.stats()["hits"] == 1

    with app.unit_of_work() as svc:                       # an edit through the app
        svc.calendar.update(event.id, {"title": "Hot yoga"}, expected_version=1)
    with app.unit_of_work() as svc:
        assert {o.title for o in svc.calendar.occurrences(*window)} == {"Hot yoga"}

    with app.engine.begin() as conn:                       # another program writes to the database directly
        conn.execute(text("UPDATE events SET title = 'Pilates'"))
    with app.unit_of_work() as svc:
        assert {o.title for o in svc.calendar.occurrences(*window)} == {"Pilates"}
    assert app.cache.stats()["stale_rebuilt"] == 2


# ---- the feed ------------------------------------------------------------------------------

def test_feed_delivers_from_any_thread_and_replays_what_a_client_missed(app):
    feed = app.feed
    feed.publish("jobs", {"id": 1})
    missed_seq = feed.publish("uploads", {"id": "u1"})["seq"]
    feed.publish("jobs", {"id": 2})

    async def client():
        loop = asyncio.get_running_loop()
        sub = feed.subscribe(loop, {"jobs"}, since=missed_seq - 1)
        assert [u["data"]["id"] for u in sub.backlog] == [2]               # only jobs, only after `since`
        await loop.run_in_executor(None, feed.publish, "jobs", {"id": 3})  # published from another thread
        feed.publish("alerts", {"id": "not wanted"})
        update = await asyncio.wait_for(sub.next(), 2)
        feed.unsubscribe(sub)
        return update

    assert asyncio.run(client())["data"] == {"id": 3}
    assert json.dumps(feed.recent())                                          # plain JSON, ready to send


def _row(app, schedule_id):
    from sqlalchemy.orm import Session

    from assistant.models import ScheduleRow
    with Session(app.engine) as session:
        row = session.get(ScheduleRow, schedule_id)
        session.expunge(row)
        return row


def test_retention_forgets_old_jobs_and_abandoned_uploads(app):
    from sqlalchemy.orm import Session

    from assistant import retention
    from assistant.models import JobRow, UploadRow
    from assistant.store import open_store
    old = T0 - timedelta(days=400)
    with Session(app.engine) as session, session.begin():
        session.add_all([
            JobRow(kind="reminder", payload={}, priority=7, status="done", run_at=old, attempts=1, max_attempts=5,
                   created_at=old, finished_at=old),
            JobRow(kind="reminder", payload={}, priority=7, status="queued", run_at=old, attempts=0, max_attempts=5,
                   created_at=old),                                            # still waiting: never removed
            UploadRow(id="half", workspace="w", folder="", filename="a.pdf", size=10, received=5,
                      status="receiving", detail="", created_at=old, updated_at=old)])
    part = app.settings.uploads_dir / "half.part"
    part.write_bytes(b"12345")
    with open_store(app.engine) as store:
        retention.apply(store, app.settings, now=T0)
    with Session(app.engine) as session:
        assert [j.status for j in session.query(JobRow)] == ["queued"]
        assert session.get(UploadRow, "half") is None
    assert not part.exists()
