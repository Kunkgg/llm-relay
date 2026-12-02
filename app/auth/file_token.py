from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.auth.base import (
    AuthConfigurationError,
    AuthCredential,
    AuthError,
    AuthExpiredError,
    AuthRefreshError,
    SingleFlightAuthProvider,
)

RefreshCallback = Callable[[], Awaitable[AuthCredential]]


def _parse_expires_at(raw: Any) -> float:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise AuthConfigurationError(
                "Token file field 'expires_at' must be a UNIX epoch timestamp or ISO-8601 string."
            ) from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    raise AuthConfigurationError(
        "Token file must include numeric UNIX epoch or ISO-8601 string field 'expires_at'."
    )


class FileTokenAuthProvider(SingleFlightAuthProvider):
    """AuthProvider reading `{access_token, expires_at}` from a local JSON file.

    This provider intentionally does NOT invent a real upstream refresh protocol.
    On expiry or forced refresh, it re-reads the token file first; if still expired
    or unchanged after an upstream 401, it delegates to an explicitly injected
    `refresh_callback` boundary or fails closed with an actionable error.
    """

    def __init__(
        self,
        *,
        token_file_path: str | Path | None,
        refresh_margin_sec: float = 60.0,
        refresh_callback: RefreshCallback | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(refresh_margin_sec=refresh_margin_sec, clock=clock)
        self._token_file_path = Path(token_file_path) if token_file_path else None
        self._refresh_callback = refresh_callback

    def _read_token_file(self) -> AuthCredential:
        if self._token_file_path is None:
            raise AuthConfigurationError(
                "AUTH_PROVIDER=file requires TOKEN_FILE_PATH to be configured."
            )
        if not self._token_file_path.exists():
            raise AuthConfigurationError(
                "Configured TOKEN_FILE_PATH does not exist; create the local token JSON file first."
            )
        try:
            raw_text = self._token_file_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise AuthConfigurationError(
                "Failed to read configured TOKEN_FILE_PATH; check file permissions."
            ) from exc

        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise AuthConfigurationError("TOKEN_FILE_PATH does not contain valid JSON.") from exc

        if not isinstance(payload, dict):
            raise AuthConfigurationError("TOKEN_FILE_PATH JSON must be an object.")

        access_token = payload.get("access_token")
        if not isinstance(access_token, str) or not access_token.strip():
            raise AuthConfigurationError(
                "TOKEN_FILE_PATH JSON must contain a non-empty string 'access_token'."
            )

        expires_at = _parse_expires_at(payload.get("expires_at"))
        token_type = payload.get("token_type", "Bearer")
        if not isinstance(token_type, str) or not token_type.strip():
            token_type = "Bearer"

        return AuthCredential(
            access_token=access_token.strip(),
            token_type=token_type.strip(),
            expires_at=expires_at,
        )

    async def _refresh_credential(
        self,
        *,
        previous: AuthCredential | None,
        force_refresh: bool,
        rejected_credential: AuthCredential | None,
    ) -> AuthCredential:
        candidate = self._read_token_file()
        now = self._clock()
        rejected_token = (
            rejected_credential.access_token
            if rejected_credential is not None
            else (previous.access_token if force_refresh and previous is not None else None)
        )

        is_fresh = not candidate.is_expired(now, self._refresh_margin_sec)
        is_unchanged_rejected = (
            rejected_token is not None and candidate.access_token == rejected_token
        )

        if is_fresh and not is_unchanged_rejected:
            return candidate

        if self._refresh_callback is not None:
            try:
                refreshed = await self._refresh_callback()
            except AuthError:
                raise
            except Exception as exc:
                raise AuthRefreshError("Injected file token refresh callback failed.") from exc
            if refreshed.is_expired(self._clock(), self._refresh_margin_sec):
                raise AuthExpiredError(
                    "Injected refresh callback returned an already-expired credential."
                )
            return refreshed

        if not is_fresh:
            raise AuthExpiredError(
                "Token in TOKEN_FILE_PATH is expired or within refresh margin, and no real "
                "token refresher is configured. Refresh the local token file or inject a "
                "custom refresh_callback."
            )

        raise AuthRefreshError(
            "Upstream rejected the token in TOKEN_FILE_PATH and the file has not been updated "
            "with a new token. Update the local token file or inject a custom refresh_callback."
        )
