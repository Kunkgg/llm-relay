from __future__ import annotations

from typing import Any


class RelayError(Exception):
    """Base error with safe client-facing message, HTTP status, and OpenAI error type/code."""

    status_code: int = 500
    error_type: str = "server_error"
    error_code: str = "internal_error"

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_type: str | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.safe_message = message
        if status_code is not None:
            self.status_code = status_code
        if error_type is not None:
            self.error_type = error_type
        if error_code is not None:
            self.error_code = error_code


class UpstreamError(RelayError):
    status_code = 502
    error_type = "upstream_error"
    error_code = "upstream_error"


class UpstreamAuthError(UpstreamError):
    status_code = 401
    error_type = "authentication_error"
    error_code = "upstream_auth_failed"


class UpstreamTimeoutError(UpstreamError):
    status_code = 504
    error_type = "timeout_error"
    error_code = "upstream_timeout"


class UpstreamConnectionError(UpstreamError):
    status_code = 502
    error_type = "upstream_error"
    error_code = "upstream_connection_failed"


class UpstreamStatusError(UpstreamError):
    status_code = 502
    error_type = "upstream_error"
    error_code = "upstream_http_error"

    def __init__(self, message: str, *, upstream_status: int) -> None:
        mapped_status = upstream_status if 400 <= upstream_status < 500 else 502
        if upstream_status == 429:
            mapped_status = 429
        super().__init__(
            message,
            status_code=mapped_status,
            error_type="rate_limit_error" if upstream_status == 429 else "upstream_error",
            error_code="upstream_rate_limited"
            if upstream_status == 429
            else f"upstream_status_{upstream_status}",
        )
        self.upstream_status = upstream_status


class UpstreamBadResponseError(UpstreamError):
    status_code = 502
    error_type = "upstream_error"
    error_code = "upstream_bad_response"


def make_error_payload(
    *,
    message: str,
    error_type: str,
    code: str,
    request_id: str,
) -> dict[str, Any]:
    """Build a safe OpenAI-compatible error payload."""
    return {
        "error": {
            "message": message,
            "type": error_type,
            "code": code,
            "request_id": request_id,
        }
    }
