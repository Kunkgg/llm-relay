from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

from app.auth.base import AuthCredential, AuthRefreshError, SingleFlightAuthProvider


class MockAuthProvider(SingleFlightAuthProvider):
    """Offline mock AuthProvider that deterministically issues and refreshes tokens."""

    def __init__(
        self,
        *,
        token_ttl_sec: float = 300.0,
        refresh_margin_sec: float = 60.0,
        token_prefix: str = "mock-token",
        refresh_delay_sec: float = 0.0,
        fail_next_refresh: bool = False,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(refresh_margin_sec=refresh_margin_sec, clock=clock)
        self._token_ttl_sec = token_ttl_sec
        self._token_prefix = token_prefix
        self._refresh_delay_sec = refresh_delay_sec
        self.fail_next_refresh = fail_next_refresh
        self.refresh_count = 0

    async def _refresh_credential(
        self,
        *,
        previous: AuthCredential | None,
        force_refresh: bool,
        rejected_credential: AuthCredential | None,
    ) -> AuthCredential:
        if self._refresh_delay_sec > 0:
            await asyncio.sleep(self._refresh_delay_sec)
        if self.fail_next_refresh:
            self.fail_next_refresh = False
            raise AuthRefreshError("Mock credential refresh failed as configured for testing.")
        self.refresh_count += 1
        expires_at = self._clock() + self._token_ttl_sec
        return AuthCredential(
            access_token=f"{self._token_prefix}-v{self.refresh_count}",
            token_type="Bearer",
            expires_at=expires_at,
        )
