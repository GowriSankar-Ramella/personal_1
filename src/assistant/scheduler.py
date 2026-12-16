"""Scheduled work: one-off and repeating jobs (reminders, the daily briefing...).

A schedule says WHAT (a job kind + payload) and WHEN: a local wall-clock start
("2026-12-21T07:00"), a time zone, and optionally a repeat rule in the same
iCalendar format as repeating events ("FREQ=DAILY", "FREQ=WEEKLY;BYDAY=MO").

Time rules (the same as for calendar events, see recurrence.py):
  - Times are wall-clock times: "every day at 07:00" is 07:00 before and after
    the clocks change. A time that does not exist (clocks jump forward) moves
    forward by the jump; a time that happens twice uses the first one.
  - timezone "local" (the default) means "wherever I am": the user's
    `timezone` setting at the moment it fires. After flying to London and
    changing the setting, the 07:00 briefing comes at 07:00 London time.
    A fixed zone ("America/New_York") pins it, e.g. for a call with others.

Firing: tick(now) looks at everything due since the schedule was last checked
(`checked_until`) and turns it into jobs, in the same transaction that moves
`checked_until` forward, so a crash can never fire something twice or lose it.

Work missed while the app was off (later than missed_grace_minutes) follows
the rule of its job kind (JobKind.missed):
  run_late - each missed run still happens, marked late    (reminders)
  merge    - all missed runs become ONE run that covers them (daily briefing,
             housekeeping)
  drop     - missed runs are skipped, and a "dropped" record says why
             (event alerts: "your 10:00 starts in 15 min" is noise at 14:00)
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from assistant.domain import parse_rule, utc_now
from assistant.jobs import KINDS
from assistant.models import ScheduleRow
from assistant.observability import obs
from assistant.recurrence import local_to_utc
from assistant.repository import DataError, NotFoundError

SCHEDULABLE = {"reminder", "daily_briefing", "event_alerts", "retention", "knowledge.refresh",
               "commitments.review", "memory.maintain"}
MAX_LOOKBACK = timedelta(days=60)    # after a very long time off, older runs are not even considered
MAX_LATE = 20                        # run_late: at most this many missed runs are done late
SCAN_LIMIT = 50_000

SYSTEM_SCHEDULES = [
    # id, kind, name, local time of day, repeat rule, payload
    ("system-event-alerts", "event_alerts", "Alerts for events starting soon", "00:00", "FREQ=MINUTELY;INTERVAL=5",
     {"every_minutes": 5, "lead_minutes": 15}),
    ("system-housekeeping", "retention", "Daily clean-up (data-keeping rules)", "03:30", "FREQ=DAILY", {}),
    ("system-knowledge-refresh", "knowledge.refresh", "Keep indexed folders in step with the disk", "00:00",
     "FREQ=MINUTELY;INTERVAL=15", {}),
    ("system-commitments-review", "commitments.review", "Follow up on promises made in meetings", "09:00",
     "FREQ=DAILY", {}),
    ("system-memory-maintain", "memory.maintain", "Tidy long-term memory (duplicates, old facts, conflicts)",
     "04:00", "FREQ=DAILY", {}),
]


class ScheduleError(DataError):
    pass


class Scheduler:
    def __init__(self, engine, queue, get_settings):
        self.engine = engine
        self.queue = queue
        self.get_settings = get_settings

    # ---- time calculations ---------------------------------------------------

    def zone_of(self, row: ScheduleRow) -> ZoneInfo:
        return ZoneInfo(self.get_settings().timezone if row.timezone == "local" else row.timezone)

    def occurrences(self, row: ScheduleRow, after: datetime, until: datetime, limit: int | None = None) -> list[datetime]:
        """UTC times of the schedule with after < time <= until."""
        zone = self.zone_of(row)
        start = datetime.fromisoformat(row.start_local)
        if not row.rrule:
            t = local_to_utc(start, zone)
            return [t] if after < t <= until else []
        rule = parse_rule(row.rrule, start, zone)
        low = after.astimezone(zone).replace(tzinfo=None) - timedelta(days=1)   # margin for odd offsets
        high = until.astimezone(zone).replace(tzinfo=None) + timedelta(days=1)
        found = []
        for n, naive in enumerate(rule.xafter(low, inc=True)):
            if naive > high or n > SCAN_LIMIT:
                break
            t = local_to_utc(naive, zone)
            if after < t <= until:
                found.append(t)
                if limit and len(found) >= limit:
                    break
        return found

    def next_run(self, row: ScheduleRow, after: datetime | None = None) -> datetime | None:
        if not row.enabled:
            return None
        after = max(after or utc_now(), row.checked_until)
        found = self.occurrences(row, after, after + timedelta(days=400), limit=1)
        return found[0] if found else None

    def describe(self, row: ScheduleRow, now: datetime | None = None) -> dict:
        nxt = self.next_run(row, now)
        return {"id": row.id, "kind": row.kind, "name": row.name, "payload": row.payload,
                "start_local": row.start_local, "timezone": row.timezone, "rrule": row.rrule,
                "enabled": row.enabled, "system": row.system, "next_run": nxt,
                "next_run_local": nxt.astimezone(self.zone_of(row)).isoformat() if nxt else None}

    # ---- managing schedules --------------------------------------------------

    def create(self, kind: str, name: str, start: datetime, tz: str = "local", rrule: str | None = None,
               payload: dict | None = None, now: datetime | None = None, schedule_id: str | None = None,
               system: bool = False) -> dict:
        now = now or utc_now()
        if kind not in SCHEDULABLE:
            raise ScheduleError(f"'{kind}' cannot be scheduled; choose from {sorted(SCHEDULABLE)}")
        if tz != "local":
            try:
                ZoneInfo(tz)
            except (ZoneInfoNotFoundError, ValueError):
                raise ScheduleError(f"'{tz}' is not a known time zone; use e.g. 'Europe/London' or 'local'") from None
        row = ScheduleRow(id=schedule_id or uuid.uuid4().hex, kind=kind, name=name, payload=payload or {},
                          timezone=tz, rrule=rrule, enabled=True, system=system, checked_until=now,
                          created_at=now, updated_at=now, start_local="")
        zone = self.zone_of(row)
        local = start.astimezone(zone) if start.tzinfo else start     # aware: convert to that zone's clock
        row.start_local = local.replace(tzinfo=None, microsecond=0).isoformat(timespec="seconds")
        if rrule:
            try:
                parse_rule(rrule, datetime.fromisoformat(row.start_local), zone)
            except ValueError as err:
                raise ScheduleError(str(err)) from None
        if self.next_run(row, now) is None:
            raise ScheduleError("that time has already passed" if not rrule else "this repeat rule never fires again")
        with Session(self.engine, expire_on_commit=False) as session, session.begin():
            if session.get(ScheduleRow, row.id) is not None:
                raise ScheduleError(f"schedule {row.id} already exists")
            session.add(row)
        obs.record("schedule.created", details={"schedule_id": row.id, "kind": kind, "rrule": rrule})
        return self.describe(row, now)

    def ensure_system_schedules(self, now: datetime | None = None) -> None:
        now = now or utc_now()
        today = now.astimezone(ZoneInfo(self.get_settings().timezone)).date()
        with Session(self.engine) as session:
            existing = set(session.scalars(select(ScheduleRow.id).where(ScheduleRow.system)))
        for sid, kind, name, at, rule, payload in SYSTEM_SCHEDULES:
            if sid not in existing:
                start = datetime.fromisoformat(f"{today.isoformat()}T{at}")
                self.create(kind, name, start, "local", rule, payload, now, schedule_id=sid, system=True)

    def get(self, schedule_id: str) -> dict:
        with Session(self.engine) as session:
            return self.describe(self._row(session, schedule_id))

    def list(self) -> list[dict]:
        with Session(self.engine) as session:
            rows = session.scalars(select(ScheduleRow).order_by(ScheduleRow.created_at)).all()
            return [self.describe(r) for r in rows]

    def set_enabled(self, schedule_id: str, enabled: bool, now: datetime | None = None) -> dict:
        """Pause or resume. Resuming does NOT replay what was due while paused (that was the user's choice)."""
        now = now or utc_now()
        with Session(self.engine) as session, session.begin():
            row = self._row(session, schedule_id)
            if enabled and not row.enabled:
                row.checked_until = now
            row.enabled, row.updated_at = enabled, now
            return self.describe(row, now)

    def delete(self, schedule_id: str) -> None:
        """Remove the schedule. Its past jobs stay in the job history."""
        with Session(self.engine) as session, session.begin():
            row = self._row(session, schedule_id)
            if row.system:
                raise ScheduleError("built-in schedules can be paused, not deleted")
            session.delete(row)

    @staticmethod
    def _row(session: Session, schedule_id: str) -> ScheduleRow:
        row = session.get(ScheduleRow, schedule_id)
        if row is None:
            raise NotFoundError(f"no schedule {schedule_id}")
        return row

    # ---- firing --------------------------------------------------------------

    def tick(self, now: datetime | None = None) -> int:
        """Turn everything that became due into jobs. Returns how many jobs were created."""
        now = now or utc_now()
        grace = timedelta(minutes=self.get_settings().missed_grace_minutes)
        created = 0
        with Session(self.engine) as session, session.begin():
            for row in session.scalars(select(ScheduleRow).where(ScheduleRow.enabled)).all():
                due = self.occurrences(row, max(row.checked_until, now - MAX_LOOKBACK), now)
                if not due:
                    continue
                with obs.run(f"schedule.{row.kind}", schedule_id=row.id):
                    created += self._fire(session, row, due, now, grace)
                row.checked_until, row.updated_at = now, now
                if not row.rrule:
                    row.enabled = False                    # a one-off has done its job
        return created

    def _fire(self, session: Session, row: ScheduleRow, due: list[datetime], now: datetime,
              grace: timedelta) -> int:
        kind = KINDS[row.kind]
        zone = self.zone_of(row)

        def local(t: datetime) -> str:
            return t.astimezone(zone).strftime("%a %d %b %H:%M")

        def add(times: list[datetime], reason: str = "") -> None:
            payload = dict(row.payload) | {"due": times[-1].isoformat(), "covers": [t.isoformat() for t in times]}
            self.queue.enqueue(session, row.kind, payload, schedule_id=row.id, reason=reason,
                               dedupe_key=f"schedule:{row.id}:{times[-1].isoformat()}")

        missed = [t for t in due if now - t > grace]
        on_time = [t for t in due if now - t <= grace]
        jobs = 0
        if missed:
            span = (f"{len(missed)} run(s) due {local(missed[0])}" +
                    (f" to {local(missed[-1])}" if len(missed) > 1 else "") + " were missed while the app was not running")
            obs.record("schedule.missed", details={"schedule_id": row.id, "count": len(missed), "rule": kind.missed})
            if kind.missed == "run_late":
                for t in missed[-MAX_LATE:]:
                    add([t], f"running late: it was due {local(t)} but the app was not running")
                    jobs += 1
                if len(missed) > MAX_LATE:
                    self.queue.add_dropped(session, row.kind, f"{len(missed) - MAX_LATE} older missed runs dropped; "
                                           f"only the newest {MAX_LATE} run late", row.id)
            elif kind.missed == "merge":
                add(missed + on_time, f"{span}; merged into one run ({kind.missed_why})")
                return 1
            else:
                self.queue.add_dropped(session, row.kind, f"{span}; dropped: {kind.missed_why}", row.id,
                                       {"count": len(missed), "first": missed[0].isoformat(),
                                        "last": missed[-1].isoformat()})
        for t in on_time:
            add([t])
            jobs += 1
        return jobs
