"""The daily briefing: today's calendar and tasks, in a few short sections.

Built from the services (so it sees exactly what the API sees), in the user's
time zone, and cached (cache.py) until an event or task changes. When the app
was off on earlier days (the briefing's "merge" rule), one briefing covers
them: it says which days were missed and what was on them.
"""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from assistant.domain import TaskStatus


def _day_window(day: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time(), zone)
    end = datetime.combine(day + timedelta(days=1), time(), zone)     # 23 or 25 hours on clock-change days
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def build_briefing(svc, zone_name: str, day: date, missed_days: list[date] = ()) -> dict:
    zone = ZoneInfo(zone_name)
    sections = []
    if missed_days:
        lines = []
        for d in missed_days:
            count = len(svc.calendar.occurrences(*_day_window(d, zone)))
            lines.append(f"{d:%a %d %b}: no briefing was made (the app was not running); {count} event(s) that day.")
        sections.append({"title": "While you were away", "lines": lines})

    events = svc.calendar.occurrences(*_day_window(day, zone))
    lines = [f"{o.start.astimezone(zone):%H:%M}-{o.end.astimezone(zone):%H:%M}  {o.title}"
             + ("  (moved)" if o.moved else "") for o in events]
    sections.append({"title": f"Calendar for {day:%A %d %B}", "lines": lines or ["Nothing on the calendar."]})

    open_tasks = svc.store.tasks.list(limit=None, status=TaskStatus.OPEN.value)
    due_today = [t for t in open_tasks if t.due and t.due.astimezone(zone).date() == day]
    overdue = [t for t in open_tasks if t.due and t.due.astimezone(zone).date() < day]
    sections.append({"title": "Tasks due today", "lines": [t.title for t in due_today] or ["None."]})
    if overdue:
        sections.append({"title": "Overdue", "lines": [f"{t.title} (due {t.due.astimezone(zone):%d %b})"
                                                       for t in sorted(overdue, key=lambda t: t.due)]})
    text = "\n\n".join(s["title"] + "\n" + "\n".join("  - " + line for line in s["lines"]) for s in sections)
    return {"date": day.isoformat(), "timezone": zone_name, "missed_days": [d.isoformat() for d in missed_days],
            "sections": sections, "text": text}


def briefing_for(app, svc, day: date, missed_days: list[date] = ()) -> dict:
    """The briefing, from the cache when nothing it depends on has changed."""
    zone_name = app.settings.timezone
    key = ("briefing", day.isoformat(), zone_name, tuple(d.isoformat() for d in missed_days))
    return app.cache.get_or_build(svc.store.session, key, {"events", "tasks"},
                                  lambda: build_briefing(svc, zone_name, day, list(missed_days)))
