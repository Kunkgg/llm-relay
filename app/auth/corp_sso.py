from __future__ import annotations

import asyncio
import time
from abc import ABC, abstractmethod
from collections.abc import Callable

from pydantic import SecretStr

from app.auth.base import (
    AuthConfigurationError,
    AuthCredential,
    AuthError,
    AuthNotImplementedError,
    AuthRefreshError,
    SingleFlightAuthProvider,
)


class SsoLoginClient(ABC):
    """Replaceable boundary for company-specific SSO login flows."""

    @abstractmethod
    async def login(self, *, username: str, password: str) -> AuthCredential:
        """Exchange credentials for an upstream AuthCredential."""

    @abstractmethod
    async def aclose(self) -> None:
        """Close any underlying HTTP or session resources."""


class UnimplementedCorpSsoClient(SsoLoginClient):
    """Fail-closed default client for AUTH_PROVIDER=corp_sso.

    Real company SSO login endpoints and protocols are intentionally omitted from
    this public repository and must be supplied outside public Git.
    """

    async def login(self, *, username: str, password: str) -> AuthCredential:
        raise AuthNotImplementedError(
            "Real corp_sso login client is not implemented in this public repository. "
            "Inject a private SsoLoginClient implementation outside public Git, or use "
            "AUTH_PROVIDER=mock for offline development."
        )

    async def aclose(self) -> None:
        return None


class MockSsoLoginClient(SsoLoginClient):
    """Offline mock SSO login client for local demos and concurrency/failure tests."""

    def __init__(
        self,
        *,
        token_ttl_sec: float = 300.0,
        login_delay_sec: float = 0.0,
        fail_next_error: Exception | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._token_ttl_sec = token_ttl_sec
        self._login_delay_sec = login_delay_sec
        self.fail_next_error = fail_next_error
        self._clock = clock
        self.login_count = 0
        self.closed = False

    async def login(self, *, username: str, password: str) -> AuthCredential:
        if self._login_delay_sec > 0:
            await asyncio.sleep(self._login_delay_sec)
        if self.fail_next_error is not None:
            err = self.fail_next_error
            self.fail_next_error = None
            raise err
        self.login_count += 1
        return AuthCredential(
            access_token=f"mock-sso-token-v{self.login_count}",
            token_type="Bearer",
            expires_at=self._clock() + self._token_ttl_sec,
        )

    async def aclose(self) -> None:
        self.closed = True


class CorpSsoPasswordAuthProvider(SingleFlightAuthProvider):
    """Single-flight SSO AuthProvider backed by an injectable SsoLoginClient."""

    def __init__(
        self,
        *,
        username: str | SecretStr | None,
        password: str | SecretStr | None,
        login_client: SsoLoginClient | None = None,
        refresh_margin_sec: float = 60.0,
        login_timeout_sec: float = 30.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(refresh_margin_sec=refresh_margin_sec, clock=clock)
        self._username = self._to_secret(username)
        self._password = self._to_secret(password)
        self._login_client: SsoLoginClient = login_client or UnimplementedCorpSsoClient()
        self._login_timeout_sec = login_timeout_sec

    @staticmethod
    def _to_secret(value: str | SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        if isinstance(value, SecretStr):
            return value if value.get_secret_value().strip() else None
        return SecretStr(value) if value.strip() else None

    async def _refresh_credential(
        self,
        *,
        previous: AuthCredential | None,
        force_refresh: bool,
        rejected_credential: AuthCredential | None,
    ) -> AuthCredential:
        if self._username is None or self._password is None:
            raise AuthConfigurationError(
                "AUTH_PROVIDER=corp_sso requires CORP_SSO_USERNAME and CORP_SSO_PASSWORD."
            )

        try:
            return await asyncio.wait_for(
                self._login_client.login(
                    username=self._username.get_secret_value(),
                    password=self._password.get_secret_value(),
                ),
                timeout=self._login_timeout_sec,
            )
        except AuthError:
            raise
        except TimeoutError as exc:
            raise AuthRefreshError("SSO login timed out.") from exc
        except Exception as exc:
            raise AuthRefreshError("SSO login failed; check private SSO client logs.") from exc

    async def aclose(self) -> None:
        await self._login_client.aclose()

    def __repr__(self) -> str:
        return (
            f"CorpSsoPasswordAuthProvider("
            f"client={type(self._login_client).__name__}, "
            f"credentials_configured={bool(self._username and self._password)})"
        )
