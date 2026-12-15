"""What each kind of background job does, and its queue rules.

  kind            priority  at once  missed while off   does
  upload.check        9        2      (not scheduled)    check an upload, store it in the workspace
  import.seed         8        1      (not scheduled)    import a seed-style folder; cancellable
  reminder            7        -      run late           tell the feed + hooks ("reminder.due")
  hook.deliver        6        1      (not scheduled)    run a local hook script (hooks.py)
  event_alerts        6        1      drop               "your 10:00 starts in 15 minutes"
  daily_briefing      5        -      merge              build the briefing, keep it for the user
  retention           1        1      merge              apply the data-keeping rules
Higher priority runs first when several jobs are due at once (Monday morning).
"""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from assistant import retention
from assistant.boundary import Boundary, OutsideBoundaryError
from assistant.briefing import briefing_for
from assistant.hooks import deliver_hook
from assistant.jobs import JobKind, PermanentJobError, register
from assistant.seed_import import SeedImporter
from assistant.store import open_store

IMPORT_BATCH = 20        # an import saves (commits) every this many items, keeping write locks short


def run_reminder(job) -> dict:
    due = datetime.fromisoformat(job.payload["due"]) if job.payload.get("due") else job.now
    late = max(0, int((job.now - due).total_seconds() // 60))
    if late <= job.app.settings.missed_grace_minutes:
        late = 0
    data = {"id": f"{job.info.schedule_id}:{due.isoformat()}", "text": job.payload.get("text", ""),
            "due": due.isoformat(), "late_by_minutes": late}
    with job.app.unit_of_work() as svc:
        svc.notify("reminder.due", data)
    job.app.feed.publish("reminders", data)
    return data


def run_briefing(job) -> dict:
    zone = ZoneInfo(job.app.settings.timezone)
    covers = job.payload.get("covers") or [job.payload.get("due") or job.now.isoformat()]
    days: list[date] = sorted({datetime.fromisoformat(t).astimezone(zone).date() for t in covers})
    with job.app.unit_of_work() as svc:
        briefing = briefing_for(job.app, svc, days[-1], days[:-1])
        svc.notify("briefing.ready", {"id": f"briefing-{briefing['date']}", "date": briefing["date"],
                                      "missed_days": briefing["missed_days"]})
    job.app.feed.publish("briefing", {"date": briefing["date"], "job_id": job.info.id})
    return briefing


def run_event_alerts(job) -> dict:
    due = datetime.fromisoformat(job.payload["due"])
    start = due + timedelta(minutes=job.payload.get("lead_minutes", 15))
    end = start + timedelta(minutes=job.payload.get("every_minutes", 5))
    alerts = []
    with job.app.unit_of_work() as svc:
        for o in svc.calendar.occurrences(start, end):
            if start <= o.start < end:                  # starts in this slot: each one is told exactly once
                alert = {"id": f"{o.event_id}:{o.start.isoformat()}", "event_id": o.event_id, "title": o.title,
                         "start": o.start.isoformat(), "local_start": o.local_start().isoformat()}
                svc.notify("event.starting", alert)
                alerts.append(alert)
    for alert in alerts:
        job.app.feed.publish("alerts", alert)
    return {"alerts": len(alerts)}


def run_retention(job) -> dict:
    with job.app.unit_of_work() as svc:
        report = retention.apply(svc.store, job.app.settings)
    return {"records": len(report.records), "old_versions": report.old_versions,
            "run_folders": len(report.run_folders)}


def run_import(job) -> dict:
    """Import a folder laid out like the seed data. Cancel stops at the next item; what was
    already saved stays (running it again skips it, because ids are stable)."""
    settings = job.app.settings
    if job.payload.get("source") == "seed":
        folder = settings.seed_dir
    else:
        try:
            folder = Boundary(settings.workspaces, settings.include_hidden_files).resolve(
                job.payload.get("workspace", ""), job.payload.get("path", ""))
        except OutsideBoundaryError:
            raise PermanentJobError("path not available") from None
    if not folder.is_dir():
        raise PermanentJobError("the folder to import does not exist" if job.payload.get("source") == "seed"
                                else "path not available")
    with open_store(job.app.engine) as store:
        def on_item(n: int, source: str) -> None:
            if n % IMPORT_BATCH == 0:
                store.session.commit()                  # keep what is done; let user requests write
                job.progress(n, None, source)           # also raises JobCancelled if asked to stop
        importer = SeedImporter(store, folder, settings.timezone, on_item=on_item)
        importer.run()
    return {"imported": importer.counts, "items_seen": importer.seen,
            "skipped": importer.skipped[:50], "skipped_total": len(importer.skipped)}


def run_upload_check(job) -> dict:
    return job.app.uploads.check_and_store(job)


for kind in (
    JobKind("upload.check", run_upload_check, priority=9, max_running=2),
    JobKind("import.seed", run_import, priority=8, max_running=1),
    JobKind("reminder", run_reminder, priority=7, missed="run_late",
            missed_why="you still want to hear about it, even late"),
    JobKind("hook.deliver", deliver_hook, priority=6, max_running=1),
    JobKind("event_alerts", run_event_alerts, priority=6, max_running=1, missed="drop",
            missed_why="alerts for events that have already started are only noise"),
    JobKind("daily_briefing", run_briefing, priority=5, missed="merge",
            missed_why="one briefing covering the missed days is more useful than several old ones"),
    JobKind("retention", run_retention, priority=1, max_running=1, missed="merge",
            missed_why="one clean-up does the work of all the missed ones"),
):
    register(kind)
