"""One error format for the whole API, and no internals leaked.

Every error response is:
    {"error": {"code": "conflict", "message": "...", "run_id": "...", "details": ...}}

  - `code` is stable, for scripts; `message` is for people.
  - `run_id` points at the observability record of the request (for bug reports).
  - Never included: stack traces, SQL, file system paths outside the boundary,
    or the values the caller sent (they might be secrets).
"""
import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.exceptions import HTTPException

from assistant.boundary import OutsideBoundaryError
from assistant.config import MissingApiKeyError, SettingsError
from assistant.jobs import JobStateError
from assistant.llm.errors import (ConfirmationNeeded, LLMExhaustedError, LLMRequestError, LLMStreamBroken,
                                  ModelUnavailableError)
from assistant.observability import current_run_id
from assistant.repository import ConflictError, DataError, InvalidReferenceError, NotFoundError
from assistant.services import FileTooLargeError, NotTextFileError, PreconditionFailed, PreconditionRequired
from assistant.uploads import OffsetMismatch

log = logging.getLogger("assistant.api")


class IdempotencyKeyReused(DataError):
    pass


def error_response(status: int, code: str, message: str, details=None, headers=None) -> JSONResponse:
    body = {"error": {"code": code, "message": message, "run_id": current_run_id(), "details": details}}
    return JSONResponse(body, status_code=status, headers=headers)


def _problems(errors) -> list[dict]:
    """pydantic errors -> [{"field": "body.title", "problem": "..."}] without the input values."""
    return [{"field": ".".join(str(p) for p in e["loc"]), "problem": e["msg"]} for e in errors]


# exception class -> (HTTP status, code). The most specific class wins.
_MAP = [
    (NotFoundError, 404, "not_found"),
    (OutsideBoundaryError, 404, "path_not_available"),
    (ConflictError, 409, "conflict"),
    (PreconditionRequired, 428, "precondition_required"),
    (PreconditionFailed, 412, "precondition_failed"),
    (InvalidReferenceError, 422, "invalid_reference"),
    (IdempotencyKeyReused, 422, "idempotency_key_reused"),
    (FileTooLargeError, 413, "file_too_large"),
    (NotTextFileError, 415, "not_a_text_file"),
    (OffsetMismatch, 409, "offset_mismatch"),
    (JobStateError, 409, "invalid_state"),
    (LLMExhaustedError, 503, "llm_unavailable"),        # every retry and fallback failed
    (LLMRequestError, 502, "llm_error"),                # failed in a way retrying won't fix
    (LLMStreamBroken, 502, "llm_stream_broken"),
    (ModelUnavailableError, 422, "model_unavailable"),
    (ConfirmationNeeded, 409, "confirmation_needed"),
    (DataError, 400, "bad_request"),
    (MissingApiKeyError, 503, "llm_not_configured"),
    (SettingsError, 422, "invalid_setting"),
]

_HTTP_CODES = {400: "bad_request", 401: "unauthorized", 403: "forbidden", 404: "not_found",
               409: "conflict",
               405: "method_not_allowed", 413: "request_too_large", 429: "rate_limited"}


def _details(exc: Exception):
    if isinstance(exc, ConflictError):
        return {"current_version": exc.current_version, "fields": sorted(exc.fields)}
    if isinstance(exc, OffsetMismatch):
        return {"offset": exc.offset}
    if isinstance(exc, (LLMExhaustedError, LLMRequestError)):
        return {"attempts": exc.attempts}
    if isinstance(exc, ConfirmationNeeded):
        return {"warnings": exc.warnings}
    return None


def describe_error(exc: Exception) -> tuple[int, str, str, object]:
    """(status, code, message, details) for an exception: used where no HTTP response
    can be sent any more, e.g. an error in the middle of a stream."""
    for exc_class, status, code in _MAP:
        if isinstance(exc, exc_class):
            return status, code, str(exc), _details(exc)
    log.exception("Unexpected error in a stream", exc_info=exc)
    return 500, "internal_error", "Something went wrong on our side. Quote the run_id when reporting it.", None


def install_error_handlers(app: FastAPI) -> None:
    for exc_class, status, code in _MAP:
        def handler(request: Request, exc: Exception, status=status, code=code):
            return error_response(status, code, str(exc), _details(exc))
        app.add_exception_handler(exc_class, handler)

    @app.exception_handler(RequestValidationError)
    def request_invalid(request: Request, exc: RequestValidationError):
        return error_response(422, "invalid_request", "the request is not valid", _problems(exc.errors()))

    @app.exception_handler(ValidationError)          # a domain rule, e.g. "end must be after start"
    def domain_invalid(request: Request, exc: ValidationError):
        return error_response(422, "invalid_request", "the request is not valid", _problems(exc.errors()))

    @app.exception_handler(ValueError)
    def value_invalid(request: Request, exc: ValueError):
        return error_response(422, "invalid_request", str(exc))

    @app.exception_handler(HTTPException)
    def http_error(request: Request, exc: HTTPException):
        return error_response(exc.status_code, _HTTP_CODES.get(exc.status_code, "http_error"),
                              str(exc.detail), headers=getattr(exc, "headers", None))

    @app.exception_handler(Exception)
    def unexpected(request: Request, exc: Exception):
        log.exception("Unexpected error handling %s %s", request.method, request.url.path)
        return error_response(500, "internal_error",
                              "Something went wrong on our side. Quote the run_id when reporting it.")
