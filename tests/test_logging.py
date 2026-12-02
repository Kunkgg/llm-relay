from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

import pytest

from app.logging_setup import (
    REDACTED,
    build_chat_request_summary,
    configure_logging,
    get_request_id,
    reset_request_id,
    sanitize_data,
    sanitize_request_id,
    scrub_string,
    set_request_id,
)
from app.settings import LogFormat, Settings


@pytest.mark.asyncio
async def test_request_id_contextvar_isolated_across_concurrent_awaits() -> None:
    assert get_request_id() == "-"

    async def worker(req_id: str, delay: float) -> tuple[str, str]:
        token = set_request_id(req_id)
        try:
            before = get_request_id()
            await asyncio.sleep(delay)
            after = get_request_id()
            return before, after
        finally:
            reset_request_id(token)

    results = await asyncio.gather(
        worker("req-alpha", 0.03),
        worker("req-beta", 0.01),
        worker("req-gamma", 0.02),
    )

    assert results == [
        ("req-alpha", "req-alpha"),
        ("req-beta", "req-beta"),
        ("req-gamma", "req-gamma"),
    ]
    assert get_request_id() == "-"


def test_sanitize_request_id_bounds_and_strips_unsafe_chars() -> None:
    cleaned = sanitize_request_id("req_123\r\nInjected-Header: bad\tvalue")
    assert "\r" not in cleaned
    assert "\n" not in cleaned
    assert " " not in cleaned
    assert cleaned.startswith("req_123")

    long_id = sanitize_request_id("a" * 200)
    assert len(long_id) <= 64

    generated = sanitize_request_id("   \r\n\t  ")
    assert generated and len(generated) <= 64 and generated != "-"


def test_recursive_sensitive_key_masking_and_bearer_scrub() -> None:
    raw = {
        "Authorization": "Bearer secret-jwt-token-123",
        "x-api-key": "my-api-key",
        "nested": {
            "Access-Token": "tok-access-1",
            "refresh_token": "tok-refresh-2",
            "apiKey": "key-3",
            "Cookie": "session=abc123",
            "corp_sso_password": "pw-4",
            "clientSecret": "sec-5",
            "note": "header was Bearer inline-bearer-98765 ok",
        },
        "items": [
            {"token": "raw-tok-6"},
            {"usage": {"prompt_tokens": 12, "completion_tokens": 34, "total_tokens": 46}},
        ],
    }

    sanitized = sanitize_data(raw, max_value_len=256)

    assert sanitized["Authorization"] == REDACTED
    assert sanitized["x-api-key"] == REDACTED
    assert sanitized["nested"]["Access-Token"] == REDACTED
    assert sanitized["nested"]["refresh_token"] == REDACTED
    assert sanitized["nested"]["apiKey"] == REDACTED
    assert sanitized["nested"]["Cookie"] == REDACTED
    assert sanitized["nested"]["corp_sso_password"] == REDACTED
    assert sanitized["nested"]["clientSecret"] == REDACTED
    assert "inline-bearer-98765" not in sanitized["nested"]["note"]
    assert "Bearer [REDACTED]" in sanitized["nested"]["note"]
    assert sanitized["items"][0]["token"] == REDACTED
    # LLM token count fields remain visible for observability
    assert sanitized["items"][1]["usage"] == {
        "prompt_tokens": 12,
        "completion_tokens": 34,
        "total_tokens": 46,
    }


def test_scrub_string_truncates_long_values() -> None:
    long_text = "x" * 100
    result = scrub_string(long_text, max_value_len=32)
    assert len(result) <= 32 + len("...(truncated)")
    assert result.endswith("...(truncated)")


def test_chat_request_summary_omits_payload_by_default() -> None:
    payload = {
        "model": "gpt-4o-mini",
        "stream": True,
        "messages": [{"role": "user", "content": "TOP_SECRET_USER_PROMPT"}],
        "tools": [
            {"type": "function", "function": {"name": "read_db", "description": "SECRET_TOOL"}}
        ],
    }

    summary = build_chat_request_summary(payload, include_payloads=False, max_value_len=128)
    serialized = json.dumps(summary)
    assert summary["model"] == "gpt-4o-mini"
    assert summary["stream"] is True
    assert summary["message_count"] == 1
    assert summary["tool_count"] == 1
    assert "TOP_SECRET_USER_PROMPT" not in serialized
    assert "SECRET_TOOL" not in serialized


def test_configure_logging_json_and_rotating_file(tmp_path: Path) -> None:
    log_file = tmp_path / "relay.log"
    stream = io.StringIO()
    settings = Settings(
        _env_file=None,
        log_format=LogFormat.JSON,
        log_file_path=str(log_file),
        log_max_bytes=4096,
        log_backup_count=2,
    )
    logger = configure_logging(settings, stream=stream, logger_name="test_llm_relay_json")

    token = set_request_id("req-log-test")
    try:
        logger.info(
            "upstream call Bearer topsecret-token-xyz",
            extra={
                "event_data": {
                    "authorization": "Bearer another-secret",
                    "status_code": 200,
                }
            },
        )
    finally:
        reset_request_id(token)

    for handler in logger.handlers:
        handler.flush()

    line = stream.getvalue().strip()
    record = json.loads(line)
    assert record["request_id"] == "req-log-test"
    assert "topsecret-token-xyz" not in line
    assert "another-secret" not in line
    assert record["data"]["authorization"] == REDACTED
    assert record["data"]["status_code"] == 200
    assert log_file.exists()
    assert "req-log-test" in log_file.read_text(encoding="utf-8")
