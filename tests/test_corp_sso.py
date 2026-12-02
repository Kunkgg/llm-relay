from __future__ import annotations

import asyncio

import pytest

from app.auth.base import (
    AuthConfigurationError,
    AuthNotImplementedError,
    AuthRefreshError,
)
from app.auth.corp_sso import (
    CorpSsoPasswordAuthProvider,
    MockSsoLoginClient,
    UnimplementedCorpSsoClient,
)


@pytest.mark.asyncio
async def test_corp_sso_real_mode_fails_closed_without_custom_client() -> None:
    provider = CorpSsoPasswordAuthProvider(
        username="corp-user-secret",
        password="corp-pass-secret",
        login_client=UnimplementedCorpSsoClient(),
    )

    with pytest.raises(AuthNotImplementedError) as exc_info:
        await provider.get_credential()
    err = str(exc_info.value)
    assert "corp-user-secret" not in err
    assert "corp-pass-secret" not in err
    await provider.aclose()


@pytest.mark.asyncio
async def test_corp_sso_missing_credentials_fails_closed() -> None:
    provider = CorpSsoPasswordAuthProvider(
        username=None,
        password=None,
        login_client=MockSsoLoginClient(),
    )
    with pytest.raises(AuthConfigurationError):
        await provider.get_credential()
    await provider.aclose()


@pytest.mark.asyncio
async def test_corp_sso_mock_client_single_flight_concurrency() -> None:
    client = MockSsoLoginClient(login_delay_sec=0.02, token_ttl_sec=300.0)
    provider = CorpSsoPasswordAuthProvider(
        username="demo-user",
        password="demo-password",
        login_client=client,
    )

    creds = await asyncio.gather(*(provider.get_credential() for _ in range(10)))
    assert client.login_count == 1
    assert len({c.access_token for c in creds}) == 1
    assert "demo-password" not in repr(provider)
    await provider.aclose()
    assert client.closed is True


@pytest.mark.asyncio
async def test_corp_sso_handles_timeout_and_failure_without_secret_leak() -> None:
    client = MockSsoLoginClient(
        login_delay_sec=0.2,
        fail_next_error=None,
    )
    provider = CorpSsoPasswordAuthProvider(
        username="user-sensitive-1",
        password="pw-sensitive-1",
        login_client=client,
        login_timeout_sec=0.02,
    )

    with pytest.raises(AuthRefreshError) as timeout_exc:
        await provider.get_credential()
    assert "user-sensitive-1" not in str(timeout_exc.value)
    assert "pw-sensitive-1" not in str(timeout_exc.value)

    failing_client = MockSsoLoginClient(
        fail_next_error=RuntimeError("upstream sso rejected pw-sensitive-2"),
    )
    provider2 = CorpSsoPasswordAuthProvider(
        username="user-sensitive-2",
        password="pw-sensitive-2",
        login_client=failing_client,
    )
    with pytest.raises(AuthRefreshError) as fail_exc:
        await provider2.get_credential()
    assert "pw-sensitive-2" not in str(fail_exc.value)
    assert "user-sensitive-2" not in str(fail_exc.value)

    # Next call recovers once transient failure clears
    cred = await provider2.get_credential()
    assert cred.access_token.startswith("mock-sso-token-")
    await provider.aclose()
    await provider2.aclose()
