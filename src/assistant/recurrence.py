"""Turning events (some repeating) into the actual occurrences in a time window.

Time-zone and clock-change rules (decided here, used everywhere):
  - Repeats follow the event's OWN time zone wall clock: "every Monday 09:00
    Europe/London" is 09:00 London time before AND after the clocks change.
  - The length of an occurrence is the event's real duration (1 hour stays 1 hour).
  - A local time that does not exist (clocks jump 02:00 -> 03:00) moves forward
    by the jump: 02:30 becomes 03:30.
  - A local time that happens twice (clocks go back) uses the FIRST one.
  - All results are returned in UTC plus the event's zone; callers show local time.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from assistant.domain import Event, parse_rule

MAX_WINDOW = timedelta(days=366)
MAX_OCCURRENCES = 2000


@dataclass(frozen=True)
class Occurrence:
    event_id: str
    title: str
    start: datetime            # UTC
    end: datetime              # UTC
    timezone: str
    original_start: datetime   # UTC; identifies the occurrence (needed to move/cancel it)
    recurring: bool
    moved: bool

    def local_start(self) -> datetime:
        return self.start.astimezone(ZoneInfo(self.timezone))


def local_to_utc(naive_local: datetime, zone: ZoneInfo) -> datetime:
    """Attach a zone to a wall-clock time, following the rules in the module doc."""
    # fold=0 picks the first of two repeated times; a missing time is read with the
    # offset from before the jump, which lands it after the jump when converted.
    return naive_local.replace(tzinfo=zone).astimezone(timezone.utc)


def check_window(start: datetime, end: datetime) -> None:
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("window start and end need a time zone")
    if end <= start:
        raise ValueError("window end must be after its start")
    if end - start > MAX_WINDOW:
        raise ValueError("window can be at most 366 days")


def expand(event: Event, window_start: datetime, window_end: datetime) -> list[Occurrence]:
    """All occurrences of `event` that overlap [window_start, window_end)."""
    check_window(window_start, window_end)
    duration = event.end - event.start
    if not event.rrule:
        if event.end > window_start and event.start < window_end:
            start, end = event.start.astimezone(timezone.utc), event.end.astimezone(timezone.utc)
            return [Occurrence(event.id, event.title, start, end, event.timezone, start, False, False)]
        return []

    zone = ZoneInfo(event.timezone)
    rule = parse_rule(event.rrule, event.local_start().replace(tzinfo=None), zone)
    overrides = {o.original_start.astimezone(timezone.utc): o for o in event.overrides}

    # Search a little wider than the window (in local time) so nothing is missed at the edges.
    margin = duration + timedelta(days=1)
    local_from = (window_start - margin).astimezone(zone).replace(tzinfo=None)
    local_to = (window_end + timedelta(days=1)).astimezone(zone).replace(tzinfo=None)

    results, seen = [], set()
    for naive in rule.between(local_from, local_to, inc=True)[:MAX_OCCURRENCES]:
        original = local_to_utc(naive, zone)
        seen.add(original)
        change = overrides.get(original)
        if change and change.cancelled:
            continue
        if change and change.start:
            start, end, moved = change.start.astimezone(timezone.utc), change.end.astimezone(timezone.utc), True
        else:
            start, end, moved = original, original + duration, False
        if end > window_start and start < window_end:
            results.append(Occurrence(event.id, event.title, start, end, event.timezone, original, True, moved))

    # An occurrence moved INTO this window from a date outside it.
    for original, change in overrides.items():
        if original in seen or not change.start:
            continue
        start, end = change.start.astimezone(timezone.utc), change.end.astimezone(timezone.utc)
        if end > window_start and start < window_end and is_occurrence(event, original):
            results.append(Occurrence(event.id, event.title, start, end, event.timezone, original, True, True))
    return sorted(results, key=lambda o: o.start)


def is_occurrence(event: Event, original_start: datetime) -> bool:
    """Is this a real, regular occurrence time of the event?"""
    original = original_start.astimezone(timezone.utc)
    if not event.rrule:
        return original == event.start.astimezone(timezone.utc)
    zone = ZoneInfo(event.timezone)
    rule = parse_rule(event.rrule, event.local_start().replace(tzinfo=None), zone)
    local = original.astimezone(zone).replace(tzinfo=None)
    return any(local_to_utc(n, zone) == original
               for n in rule.between(local - timedelta(hours=3), local + timedelta(hours=3), inc=True))


def find_clashes(candidate: Event, others: list[Event], days_ahead: int = 30) -> list[Occurrence]:
    """Occurrences of other events that overlap the candidate's next occurrences (a hint only)."""
    window_start = candidate.start
    window_end = candidate.end if not candidate.rrule else candidate.start + timedelta(days=days_ahead)
    window_end = max(window_end, window_start + timedelta(minutes=1))
    mine = expand(candidate, window_start, window_end)[:50]
    clashes = {}
    for other in others:
        if other.id == candidate.id:
            continue
        for theirs in expand(other, window_start, window_end):
            if any(m.start < theirs.end and theirs.start < m.end for m in mine):
                clashes[(theirs.event_id, theirs.start)] = theirs
    return sorted(clashes.values(), key=lambda o: o.start)
