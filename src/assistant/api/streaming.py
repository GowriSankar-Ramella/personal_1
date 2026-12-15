"""Sending output bit by bit (Server-Sent Events), with the client able to stop it.

    GET /api/v2/briefing/stream     ->  text/event-stream
        event: start   data: {"stream_id": "..."}
        event: chunk   data: {"text": "Calendar "}        (many of these)
        event: end     data: {"reason": "complete" | "stopped" | "client_left", "chunks": 42}

The client can stop a stream in two ways:
  - simply close the connection (we notice before the next piece and stop
    working on it: no wasted effort), or
  - POST /api/v2/streams/{stream_id}/stop (e.g. a "stop" button in another tab).

M5 streams model answers through the same helper. The pieces come from a
normal Python iterator, fetched in a worker thread, so the event loop keeps
serving other requests while a model is writing.
"""
import asyncio
import json
import threading
import time
import uuid
from typing import AsyncIterator, Iterable

from fastapi import Request
from fastapi.responses import StreamingResponse

from assistant.observability import obs


class StreamRegistry:
    """Open streams and their stop switches (threading.Event: any thread may press it)."""

    def __init__(self):
        self._stops: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def open(self) -> tuple[str, threading.Event]:
        stream_id, stop = uuid.uuid4().hex[:16], threading.Event()
        with self._lock:
            self._stops[stream_id] = stop
        return stream_id, stop

    def stop(self, stream_id: str) -> bool:
        with self._lock:
            stop = self._stops.get(stream_id)
        if stop is None:
            return False
        stop.set()
        return True

    def close(self, stream_id: str) -> None:
        with self._lock:
            self._stops.pop(stream_id, None)

    def open_ids(self) -> list[str]:
        with self._lock:
            return list(self._stops)


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


_DONE = object()


def _next_piece(pieces):
    return next(pieces, _DONE)


async def sse_events(request, stream_id: str, stop: threading.Event, pieces: Iterable, pace: float,
                     registry: StreamRegistry, name: str) -> AsyncIterator[str]:
    """pieces: str -> a "chunk" event; (event_name, dict) -> that event (e.g. "done").

    Each piece is fetched in a worker thread, because making it may take a while
    (a model writing its answer). Meanwhile the event loop keeps serving others.
    When we stop early, pieces.close() tells the producer to stop working.
    """
    run = obs.detached_run(f"stream.{name}")
    started, sent, reason = time.perf_counter(), 0, "complete"
    iterator = iter(pieces)
    obs.record_to(run, "stream.start", details={"stream_id": stream_id})
    try:
        yield sse("start", {"stream_id": stream_id})
        while True:
            if stop.is_set():
                reason = "stopped"
                break
            if await request.is_disconnected():
                reason = "client_left"
                break
            try:
                piece = await asyncio.to_thread(_next_piece, iterator)
            except Exception as err:                  # e.g. every model failed
                from assistant.api.errors import describe_error
                status, code, message, details = describe_error(err)
                reason = "error"
                yield sse("error", {"code": code, "message": message, "details": details})
                break
            if piece is _DONE:
                break
            if isinstance(piece, tuple):
                yield sse(piece[0], piece[1])
                continue
            yield sse("chunk", {"text": piece})
            sent += 1
            if pace:
                await asyncio.sleep(pace)             # hand control back to the event loop between pieces
        yield sse("end", {"reason": reason, "chunks": sent})
    except (asyncio.CancelledError, GeneratorExit):
        reason = "client_left"                    # the connection closed while we were sending
        raise
    finally:
        registry.close(stream_id)
        close = getattr(iterator, "close", None)
        if close is not None:
            try:
                await asyncio.to_thread(close)    # e.g. a model answer: saves what was shown, stops the model
            except Exception:
                pass
        obs.record_to(run, "stream.end", duration_ms=round((time.perf_counter() - started) * 1000, 2),
                      details={"stream_id": stream_id, "reason": reason, "chunks": sent})


def stream_text(request: Request, registry: StreamRegistry, name: str, pieces: Iterable,
                pace: float = 0.03) -> StreamingResponse:
    stream_id, stop = registry.open()
    return StreamingResponse(sse_events(request, stream_id, stop, pieces, pace, registry, name),
                             media_type="text/event-stream",
                             headers={"X-Stream-Id": stream_id, "Cache-Control": "no-cache"})
