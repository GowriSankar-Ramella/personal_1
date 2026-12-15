"""How a model call can fail, in a few plain kinds.

Every provider has its own exception classes. classify() turns them into ONE
small vocabulary, so the user's settings can say "retry on rate_limited,
move to the next model on credit_exhausted" without knowing any SDK.

    timeout           the model took longer than llm_timeout_seconds
    rate_limited      too many requests right now (429)
    overloaded        the provider is busy (529)
    server_error      the provider broke (5xx)
    connection        no network / provider unreachable (e.g. offline)
    credit_exhausted  out of credit or over a spend limit
    auth              the key is wrong or lacks permission
    model_not_found   the provider does not know this model id
    invalid_request   our request was refused as invalid (retrying won't help)
    bad_output        the answer was empty or its tool call was not valid JSON
    unknown           anything else
"""
from assistant.config import MissingApiKeyError, SettingsError
from assistant.redaction import redact
from assistant.repository import DataError


class ProviderError(Exception):
    """A failure already put into one of the kinds above (used by providers and fakes)."""

    def __init__(self, kind: str, message: str = "", retry_after: float | None = None):
        super().__init__(message or kind)
        self.kind = kind
        self.retry_after = retry_after


class BadOutputError(ProviderError):
    def __init__(self, message: str):
        super().__init__("bad_output", message)


def _status(exc) -> int | None:
    return getattr(exc, "status_code", None)


def _retry_after(exc) -> float | None:
    response = getattr(exc, "response", None)
    try:
        value = response.headers.get("retry-after") if response is not None else None
        return float(value) if value else None
    except (TypeError, ValueError):
        return None


def classify(exc: BaseException) -> ProviderError:
    """Any exception from a model call -> ProviderError with a kind and a SAFE message."""
    if isinstance(exc, ProviderError):
        return ProviderError(exc.kind, redact(str(exc))[:500], exc.retry_after)
    message = redact(str(exc))[:500]
    try:
        import anthropic
    except ImportError:          # pragma: no cover - anthropic is a requirement
        anthropic = None

    if anthropic is not None and isinstance(exc, anthropic.AnthropicError):
        lowered = message.lower()
        if isinstance(exc, anthropic.APITimeoutError):
            return ProviderError("timeout", message)
        if isinstance(exc, anthropic.APIConnectionError):
            return ProviderError("connection", message)
        if isinstance(exc, anthropic.RateLimitError):
            return ProviderError("rate_limited", message, _retry_after(exc))
        if isinstance(exc, anthropic.OverloadedError):
            return ProviderError("overloaded", message, _retry_after(exc))
        if (isinstance(exc, anthropic.PaymentRequiredError) or _status(exc) == 402
                or "credit" in lowered or "spend limit" in lowered or "billing" in lowered):
            return ProviderError("credit_exhausted", message)
        if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
            return ProviderError("auth", message)
        if isinstance(exc, anthropic.NotFoundError):
            return ProviderError("model_not_found", message)
        status = _status(exc)
        if status is not None and status >= 500:
            return ProviderError("server_error", message)
        if isinstance(exc, (anthropic.BadRequestError, anthropic.UnprocessableEntityError)):
            return ProviderError("invalid_request", message)
        return ProviderError("unknown", message)

    if isinstance(exc, TimeoutError):
        return ProviderError("timeout", message)
    if isinstance(exc, ConnectionError):
        return ProviderError("connection", message)
    return ProviderError("unknown", f"{type(exc).__name__}: {message}")


# ---- what the gateway raises to its callers ---------------------------------

def describe_attempts(attempts: list[dict]) -> str:
    """'claude-sonnet-5-5: rate_limited x3; claude-haiku-5-5: credit_exhausted'"""
    parts: list[str] = []
    for model in dict.fromkeys(a["model"] for a in attempts):
        mine = [a for a in attempts if a["model"] == model]
        kinds = [a["error_kind"] or a["status"] for a in mine]
        summary = ", ".join(f"{k} x{kinds.count(k)}" if kinds.count(k) > 1 else k for k in dict.fromkeys(kinds))
        parts.append(f"{model}: {summary}")
    return "; ".join(parts)


class LLMExhaustedError(DataError):
    """Every retry and every fallback model failed. `attempts` says what was tried."""

    def __init__(self, attempts: list[dict]):
        self.attempts = attempts
        kinds = {a["error_kind"] for a in attempts if a["status"] == "error"}
        hint = ""
        if kinds == {"connection"}:
            hint = (" It looks like this computer is offline. Your conversations can still be read "
                    "(GET /api/v2/conversations); try the question again when you are back online.")
        elif kinds and kinds <= {"credit_exhausted", "auth"}:
            hint = " Check the API key and the account's credit."
        elif not kinds:
            hint = " No model could be used: see the reasons above and GET /api/v2/llm/models."
        super().__init__(f"No model could answer after all retries and fallbacks. Tried: "
                         f"{describe_attempts(attempts)}.{hint}")


class LLMRequestError(DataError):
    """A failure that retrying or another model would not fix (e.g. an invalid request)."""

    def __init__(self, error: ProviderError, attempts: list[dict]):
        self.kind = error.kind
        self.attempts = attempts
        super().__init__(f"The model call failed ({error.kind}) and this kind of failure is not retried: "
                         f"{error}")


class LLMStreamBroken(DataError):
    """The model failed in the middle of a streamed answer (after text was already shown)."""


class ModelUnavailableError(DataError):
    """A model change was refused: the model is unknown, disabled or cannot be reached."""


class ConfirmationNeeded(DataError):
    """A model change needs the user's OK (stronger or more expensive). Send confirm=true."""

    def __init__(self, warnings: list[str]):
        self.warnings = warnings
        super().__init__("This change needs confirmation: " + " ".join(warnings) + " Send confirm=true to go ahead.")


__all__ = ["ProviderError", "BadOutputError", "classify", "LLMExhaustedError", "LLMRequestError",
           "LLMStreamBroken", "ModelUnavailableError", "ConfirmationNeeded", "MissingApiKeyError",
           "SettingsError", "describe_attempts"]
