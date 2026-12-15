"""Safe retries: the same write sent twice is carried out once.

A caller adds a header `Idempotency-Key: <any unique string>` to a write.
  - First time: the write happens and its answer is stored WITH the write,
    in the same transaction (so a crash can't leave one without the other).
  - Same key + same request again: the stored answer is returned, marked
    `Idempotent-Replayed: true`. Nothing is done twice.
  - Same key + a DIFFERENT request: refused (422), so a bug in the caller
    can't silently get someone else's answer.
Keys are kept for a day (removed by retention).
"""
import hashlib
from typing import Callable

from fastapi import Request
from fastapi.responses import JSONResponse

from assistant.api.errors import IdempotencyKeyReused
from assistant.domain import utc_now
from assistant.models import IdempotencyRow
from assistant.repository import DataError

Result = tuple[int, dict | list | None, dict]     # (status code, JSON body, headers)


def idempotent(svc, request: Request, key: str | None, body_text: str, action: Callable[[], Result]) -> JSONResponse:
    if not key:
        status, body, headers = action()
        return JSONResponse(body, status_code=status, headers=headers)
    if len(key) > 200:
        raise DataError("Idempotency-Key is too long (max 200 characters)")
    target = f"{request.method} {request.url.path}?{request.url.query}\n{body_text}"
    fingerprint = hashlib.sha256(target.encode("utf-8")).hexdigest()

    session = svc.store.session
    stored = session.get(IdempotencyRow, key)
    if stored is not None:
        if stored.fingerprint != fingerprint:
            raise IdempotencyKeyReused("this Idempotency-Key was already used for a different request")
        headers = {**stored.response["headers"], "Idempotent-Replayed": "true"}
        return JSONResponse(stored.response["body"], status_code=stored.status_code, headers=headers)

    status, body, headers = action()
    session.add(IdempotencyRow(key=key, fingerprint=fingerprint, status_code=status,
                               response={"body": body, "headers": headers}, created_at=utc_now()))
    return JSONResponse(body, status_code=status, headers=headers)
