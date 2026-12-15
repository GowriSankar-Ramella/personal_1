"""Keeping results for reuse, without ever showing out-of-date information.

Where it helps: expanding repeating events into a calendar window (the API's
/calendar, clash hints and the daily briefing all ask for it, and a weekly
meeting over a year is ~50 date calculations per event), and the briefing.

How it stays correct: every cached value remembers the CHANGE COUNTERS of the
tables it was built from (data_versions; database triggers raise them on
every insert, update or delete, whoever makes the change: the API, a job,
the CLI or another program). Before a cached value is used, the counters are
read again (one tiny query). Different counters = the data changed = the
value is thrown away and rebuilt. So the cache can only ever save time,
never return something stale.

Values that depend on the clock ("today") include the date in their key.
"""
import threading
from collections import OrderedDict
from typing import Callable

from sqlalchemy import select

from assistant.models import DataVersionRow
from assistant.observability import obs


def data_versions(session, kinds: set[str]) -> tuple:
    rows = session.execute(select(DataVersionRow.kind, DataVersionRow.version)
                           .where(DataVersionRow.kind.in_(kinds)))
    return tuple(sorted(rows))


class ResultCache:
    def __init__(self, max_entries: int = 256):
        self.max_entries = max_entries
        self._items: OrderedDict = OrderedDict()     # key -> (versions, value); oldest first
        self._lock = threading.Lock()
        self.hits = self.misses = self.stale = 0

    def get_or_build(self, session, key: tuple, depends_on: set[str], build: Callable[[], object]):
        versions = data_versions(session, depends_on)
        with self._lock:
            found = self._items.get(key)
            if found is not None and found[0] == versions:
                self._items.move_to_end(key)
                self.hits += 1
                return found[1]
            if found is not None:
                self.stale += 1
            self.misses += 1
        value = build()
        with self._lock:
            self._items[key] = (versions, value)
            self._items.move_to_end(key)
            while len(self._items) > self.max_entries:
                self._items.popitem(last=False)      # forget the least recently used
        obs.record("cache.build", details={"key": str(key[0]), "versions": str(versions)})
        return value

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def stats(self) -> dict:
        with self._lock:
            return {"entries": len(self._items), "max_entries": self.max_entries,
                    "hits": self.hits, "misses": self.misses, "stale_rebuilt": self.stale}
