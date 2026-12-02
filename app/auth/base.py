from __future__ import annotations

import asyncio
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field, replace


class AuthError(Exception):
    """Base authentication error carrying only safe client/log messages."""

    status_code: int = 401
    error_code: str = "auth_error"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.safe_message = message


class AuthConfigurationError(AuthError):
    status_code = 500
    error_code = "auth_configuration_error"


class AuthExpiredError(AuthError):
    status_code = 401
    error_code = "auth_token_expired"


class AuthRefreshError(AuthError):
    status_code = 401
    error_code = "auth_refresh_failed"


class AuthNotImplementedError(AuthError):
    status_code = 501
    error_code = "auth_not_implemented"


@dataclass(frozen=True, slots=True)
class AuthCredential:
    """Upstream authentication credential.

    Time semantics:
    - `expires_at` is a UTC POSIX epoch timestamp in seconds (`float`), or `None`
      when expiry is unknown/unbounded.
    - `version` is a monotonically increasing credential generation assigned by
      the provider to coordinate single-flight refreshes and delayed 401 handling.
    - Secret values (`access_token`, `extra_headers`) are excluded from `repr`/`str`.
    """

    access_token: str = field(repr=False)
    token_type: str = "Bearer"
    expires_at: float | None = None
    version: int = 0
    extra_headers: dict[str, str] = field(default_factory=dict, repr=False)

    def is_expired(self, now_epoch: float, margin_sec: float = 0.0) -> bool:
        if self.expires_at is None:
            return False
        return (self.expires_at - margin_sec) <= now_epoch

    def auth_headers(self) -> dict[str, str]:
        headers = dict(self.extra_headers)
        headers["Authorization"] = f"{self.token_type} {self.access_token}"
        return headers

    def __repr__(self) -> str:
        header_names = sorted(self.extra_headers.keys())
        return (
            f"AuthCredential(token_type={self.token_type!r}, "
            f"expires_at={self.expires_at!r}, version={self.version!r}, "
            f"extra_header_keys={header_names!r}, access_token='[REDACTED]')"
        )

    def __str__(self) -> str:
        return self.__repr__()


class AuthProvider(ABC):
    """Injectable contract for obtaining and refreshing upstream credentials."""

    @abstractmethod
    async def get_credential(
        self,
        *,
        force_refresh: bool = False,
        rejected_version: int | None = None,
        rejected_credential: AuthCredential | None = None,
    ) -> AuthCredential:
        """Return a valid credential, refreshing on expiry or upstream 401 rejection."""

    @abstractmethod
    async def aclose(self) -> None:
        """Release any underlying network or file resources."""


class SingleFlightAuthProvider(AuthProvider):
    """Base AuthProvider implementing generation-aware single-flight refresh.

    Prevents refresh storms under:
    - concurrent expiry
    - concurrent forced refresh (multiple simultaneous 401s)
    - delayed 401 from an older credential version after a newer version was issued
    """

    def __init__(
        self,
        *,
        refresh_margin_sec: float = 60.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if refresh_margin_sec < 0:
            raise ValueError("refresh_margin_sec must be >= 0")
        self._refresh_margin_sec = refresh_margin_sec
        self._clock = clock
        self._lock = asyncio.Lock()
        self._credential: AuthCredential | None = None
        self._version: int = 0

    def _is_usable(self, cred: AuthCredential | None, now: float) -> bool:
        return cred is not None and not cred.is_expired(now, self._refresh_margin_sec)

    async def get_credential(
        self,
        *,
        force_refresh: bool = False,
        rejected_version: int | None = None,
        rejected_credential: AuthCredential | None = None,
    ) -> AuthCredential:
        if rejected_version is None and rejected_credential is not None:
            rejected_version = rejected_credential.version

        now = self._clock()
        current = self._credential
        observed_version = self._version

        if not force_refresh and self._is_usable(current, now):
            assert current is not None
            return current

        if (
            force_refresh
            and rejected_version is not None
            and self._version > rejected_version
            and self._is_usable(current, now)
        ):
            assert current is not None
            return current

        async with self._lock:
            now = self._clock()
            current = self._credential

            if not force_refresh and self._is_usable(current, now):
                assert current is not None
                return current

            if force_refresh and self._is_usable(current, now):
                if rejected_version is not None and self._version > rejected_version:
                    assert current is not None
                    return current
                if rejected_version is None and self._version > observed_version:
                    assert current is not None
                    return current

            refreshed = await self._refresh_credential(
                previous=current,
                force_refresh=force_refresh,
                rejected_credential=rejected_credential,
            )
            self._version += 1
            stamped = replace(refreshed, version=self._version)
            self._credential = stamped
            return stamped

    @abstractmethod
    async def _refresh_credential(
        self,
        *,
        previous: AuthCredential | None,
        force_refresh: bool,
        rejected_credential: AuthCredential | None,
    ) -> AuthCredential:
        """Fetch or refresh a credential while holding the single-flight lock."""

    async def aclose(self) -> None:
        return None
