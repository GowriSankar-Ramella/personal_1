"""The live progress feed: ONE stream that carries updates about everything.

    feed.publish("jobs", {"id": 7, "status": "running", "done": 40, "total": 120})
    feed.publish("uploads", {"id": "ab12", "received": 3_000_000, "size": 9_000_000})

A client (WebSocket /api/v2/feed) subscribes once and sees every topic, or
only the topics it asks for. Each update has a sequence number, and the last
1000 are kept in memory, so a client that reconnects can say "I saw up to
#512" and get what it missed (`since=512`).

Thread rules: publish() may be called from ANY thread (jobs run in worker
threads); each subscriber is an asyncio queue on the server's event loop, so
we hand updates over with loop.call_soon_threadsafe. A slow subscriber never
slows the publisher: if its queue is full, it is marked "lagged" and the
oldest update is dropped.
"""
import asyncio
import threading
from collections import deque
from datetime import datetime, timezone

KEEP = 1000
QUEUE_SIZE = 500


class Subscription:
    def __init__(self, loop: asyncio.AbstractEventLoop, topics: set[str]):
        self.loop = loop
        self.topics = topics            # empty = everything
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_SIZE)
        self.lagged = False
        self.backlog: list[dict] = []   # updates published before subscribing (see `since`)

    def wants(self, update: dict) -> bool:
        return not self.topics or update["topic"] in self.topics

    def push(self, update: dict) -> None:
        self.loop.call_soon_threadsafe(self._put, update)

    def _put(self, update: dict) -> None:            # runs on the event loop
        if self.queue.full():
            self.lagged = True
            self.queue.get_nowait()                  # drop the oldest, keep the newest
        self.queue.put_nowait(update)

    async def next(self) -> dict:
        return await self.queue.get()


class ProgressFeed:
    def __init__(self, keep: int = KEEP):
        self._lock = threading.Lock()
        self._seq = 0
        self._recent: deque[dict] = deque(maxlen=keep)
        self._subscribers: set[Subscription] = set()

    def publish(self, topic: str, data: dict) -> dict:
        with self._lock:
            self._seq += 1
            update = {"seq": self._seq, "topic": topic,
                      "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "data": data}
            self._recent.append(update)
            subscribers = list(self._subscribers)
        for sub in subscribers:
            if sub.wants(update):
                try:
                    sub.push(update)
                except RuntimeError:                 # its event loop is closed: the client is gone
                    self.unsubscribe(sub)
        return update

    def subscribe(self, loop, topics: set[str] | None = None, since: int | None = None) -> Subscription:
        sub = Subscription(loop, set(topics or ()))
        with self._lock:
            if since is not None:
                sub.backlog = [u for u in self._recent if u["seq"] > since and sub.wants(u)]
            self._subscribers.add(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        with self._lock:
            self._subscribers.discard(sub)

    def recent(self, topics: set[str] | None = None, since: int = 0) -> list[dict]:
        with self._lock:
            return [u for u in self._recent if u["seq"] > since and (not topics or u["topic"] in topics)]

    @property
    def last_seq(self) -> int:
        return self._seq
