"""Hide secrets before anything is written to a log or a run file.

Used by both logging_setup.py and observability.py, so there is ONE place
that decides what "sensitive" means.
"""
import re

# Text patterns that look like secrets, whatever their value.
_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]+"),                 # Anthropic API keys
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]+"),          # Authorization headers
    re.compile(r"(?i)\b(api[_-]?key|token|password|secret)\b(\s*[=:]\s*)[^\s,;]+"),
]

# Exact secret values we know about (the real API key and API token).
# config.py registers them here when settings are loaded.
_known_secrets: set[str] = set()

# Field names whose VALUE must never be stored, e.g. {"api_key": "..."}.
# "tokens" (plural) is a count of model tokens, e.g. "input_tokens": 1200, so it stays visible.
SENSITIVE_KEY = re.compile(r"(?i)(key|token(?!s)|password|secret|authorization)")

MASK = "[REDACTED]"


def register_secret(value: str | None) -> None:
    """Remember an exact secret value so it is masked wherever it appears."""
    if value and len(value) >= 6:  # very short values would mask normal words
        _known_secrets.add(value)


def redact(text: str) -> str:
    """Return text with every known or secret-looking value replaced by MASK."""
    for secret in _known_secrets:
        text = text.replace(secret, MASK)
    text = _PATTERNS[0].sub(MASK, text)
    text = _PATTERNS[1].sub(f"Bearer {MASK}", text)
    text = _PATTERNS[2].sub(lambda m: f"{m.group(1)}{m.group(2)}{MASK}", text)
    return text


def redact_dict(data: dict, max_len: int = 200) -> dict:
    """Clean a dict of details: mask sensitive keys, redact and shorten values."""
    clean = {}
    for key, value in data.items():
        if SENSITIVE_KEY.search(str(key)):
            clean[key] = MASK
        elif isinstance(value, (int, float, bool)) or value is None:
            clean[key] = value
        else:
            text = redact(str(value))
            clean[key] = text if len(text) <= max_len else text[:max_len] + "…"
    return clean
