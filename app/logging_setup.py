from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import re
import sys
import uuid
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, TextIO

from app.settings import LogFormat, Settings

REDACTED = "[REDACTED]"
MAX_REQUEST_ID_LEN = 64

_request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

_REQUEST_ID_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._:-]+")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_BASIC_RE = re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/=]+")
_KEY_SEP_RE = re.compile(r"[\s\-_]+")

# Benign LLM token-count keys that must NOT be masked despite containing "token".
_BENIGN_TOKEN_COUNT_KEYS = frozenset(
    {
        "prompttokens",
        "completiontokens",
        "totaltokens",
        "maxtokens",
        "maxcompletiontokens",
        "cachedtokens",
        "reasoningtokens",
        "inputtokens",
        "outputtokens",
        "acceptedpredictiontokens",
        "rejectedpredictiontokens",
        "audiotokens",
    }
)

# Normalized sensitive substrings (lowercased, separators removed).
_SENSITIVE_KEY_STEMS = (
    "authorization",
    "cookie",
    "accesstoken",
    "refreshtoken",
    "idtoken",
    "authtoken",
    "bearertoken",
    "sessiontoken",
    "csrftoken",
    "token",
    "password",
    "passwd",
    "secret",
    "apikey",
    "privatekey",
    "credential",
)


def sanitize_request_id(raw: str | None) -> str:
    """Sanitize and bound an inbound request ID, generating one if empty/invalid."""
    if raw:
        # Stop at CR/LF to avoid pulling injected header lines into the ID
        first_line = raw.splitlines()[0] if raw.splitlines() else ""
        cleaned = _REQUEST_ID_UNSAFE_RE.sub("", first_line.strip())
        if cleaned:
            return cleaned[:MAX_REQUEST_ID_LEN]
    return f"req-{uuid.uuid4().hex[:16]}"


def get_request_id() -> str:
    return _request_id_var.get()


def set_request_id(request_id: str | None) -> contextvars.Token[str]:
    return _request_id_var.set(sanitize_request_id(request_id))


def reset_request_id(token: contextvars.Token[str]) -> None:
    _request_id_var.reset(token)


def is_sensitive_key(key: str) -> bool:
    normalized = _KEY_SEP_RE.sub("", key.strip().lower())
    if not normalized or normalized in _BENIGN_TOKEN_COUNT_KEYS:
        return False
    return any(stem in normalized for stem in _SENSITIVE_KEY_STEMS)


def scrub_string(value: str, *, max_value_len: int = 256) -> str:
    scrubbed = _BEARER_RE.sub(f"Bearer {REDACTED}", value)
    scrubbed = _BASIC_RE.sub(f"Basic {REDACTED}", scrubbed)
    if len(scrubbed) > max_value_len:
        return f"{scrubbed[:max_value_len]}...(truncated)"
    return scrubbed


def sanitize_data(value: Any, *, max_value_len: int = 256, _depth: int = 0) -> Any:
    """Recursively mask sensitive keys, scrub Bearer tokens, and truncate strings."""
    if _depth > 16:
        return "...(max_depth)"
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if is_sensitive_key(key_str):
                sanitized[key_str] = REDACTED
            else:
                sanitized[key_str] = sanitize_data(
                    v, max_value_len=max_value_len, _depth=_depth + 1
                )
        return sanitized
    if isinstance(value, (list, tuple)):
        return [
            sanitize_data(item, max_value_len=max_value_len, _depth=_depth + 1) for item in value
        ]
    if isinstance(value, str):
        return scrub_string(value, max_value_len=max_value_len)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return scrub_string(str(value), max_value_len=max_value_len)


def build_chat_request_summary(
    payload: dict[str, Any],
    *,
    include_payloads: bool = False,
    max_value_len: int = 256,
) -> dict[str, Any]:
    """Produce a safe summary of a chat completion request.

    By default (`include_payloads=False`), message contents and tool definitions are
    never included in logs.
    """
    messages = payload.get("messages")
    tools = payload.get("tools")
    summary: dict[str, Any] = {
        "model": payload.get("model"),
        "stream": bool(payload.get("stream", False)),
        "message_count": len(messages) if isinstance(messages, list) else 0,
        "tool_count": len(tools) if isinstance(tools, list) else 0,
        "has_tool_choice": payload.get("tool_choice") is not None,
    }
    if include_payloads:
        summary["payload"] = sanitize_data(payload, max_value_len=max_value_len)
    return sanitize_data(summary, max_value_len=max_value_len)


class RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = get_request_id()
        return True


class JsonLogFormatter(logging.Formatter):
    def __init__(self, *, max_value_len: int = 256) -> None:
        super().__init__()
        self._max_value_len = max_value_len

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "request_id": getattr(record, "request_id", get_request_id()),
            "message": scrub_string(record.getMessage(), max_value_len=self._max_value_len),
        }
        event_data = getattr(record, "event_data", None)
        if event_data is not None:
            payload["data"] = sanitize_data(event_data, max_value_len=self._max_value_len)
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class TextLogFormatter(logging.Formatter):
    def __init__(self, *, max_value_len: int = 256) -> None:
        super().__init__()
        self._max_value_len = max_value_len

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.now(UTC).isoformat()
        req_id = getattr(record, "request_id", get_request_id())
        msg = scrub_string(record.getMessage(), max_value_len=self._max_value_len)
        event_data = getattr(record, "event_data", None)
        if event_data is not None:
            safe_data = json.dumps(
                sanitize_data(event_data, max_value_len=self._max_value_len),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            return f"{ts} {record.levelname} [{req_id}] {record.name}: {msg} data={safe_data}"
        return f"{ts} {record.levelname} [{req_id}] {record.name}: {msg}"


def configure_logging(
    settings: Settings,
    *,
    stream: TextIO | None = None,
    logger_name: str = "llm_relay",
) -> logging.Logger:
    """Configure the application logger with JSON or text formatting and optional file rotation."""
    logger = logging.getLogger(logger_name)
    logger.setLevel(getattr(logging, settings.log_level.value))
    logger.propagate = False

    # Close and clear previous handlers to stay idempotent across reloads/tests
    for existing in list(logger.handlers):
        logger.removeHandler(existing)
        with contextlib.suppress(Exception):
            existing.close()

    formatter: logging.Formatter
    if settings.log_format is LogFormat.JSON:
        formatter = JsonLogFormatter(max_value_len=settings.log_max_value_len)
    else:
        formatter = TextLogFormatter(max_value_len=settings.log_max_value_len)

    req_filter = RequestIdFilter()

    stream_handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(req_filter)
    logger.addHandler(stream_handler)

    if settings.log_file_path:
        log_path = Path(settings.log_file_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=settings.log_max_bytes,
            backupCount=settings.log_backup_count,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        file_handler.addFilter(req_filter)
        logger.addHandler(file_handler)

    return logger
