from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.auth.base import (
    AuthConfigurationError,
    AuthCredential,
    AuthExpiredError,
    AuthRefreshError,
)
from app.auth.file_token import FileTokenAuthProvider
from app.auth.mock import MockAuthProvider


class FakeEpochClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_auth_credential_excludes_secrets_from_repr_and_str() -> None:
    cred = AuthCredential(
        access_token="very-secret-access-token-12345",
        expires_at=1_700_000_600.0,
        version=1,
        extra_headers={"X-Session-Cookie": "secret-cookie-value"},
    )
    rendered = f"{cred!r}\n{cred!s}"
    assert "very-secret-access-token-12345" not in rendered
    assert "secret-cookie-value" not in rendered
    assert cred.is_expired(1_700_000_500.0, margin_sec=60.0) is False
    assert cred.is_expired(1_700_000_550.0, margin_sec=60.0) is True


@pytest.mark.asyncio
async def test_mock_auth_single_flight_under_10_concurrent_expiry_calls() -> None:
    clock = FakeEpochClock(1_700_000_000.0)
    provider = MockAuthProvider(
        token_ttl_sec=120.0,
        refresh_margin_sec=10.0,
        refresh_delay_sec=0.02,
        clock=clock,
    )

    first_batch = await asyncio.gather(*(provider.get_credential() for _ in range(10)))
    assert provider.refresh_count == 1
    assert len({c.access_token for c in first_batch}) == 1
    assert {c.version for c in first_batch} == {1}

    # Advance past expiry margin -> 10 concurrent calls still refresh once
    clock.advance(115.0)
    second_batch = await asyncio.gather(*(provider.get_credential() for _ in range(10)))
    assert provider.refresh_count == 2
    assert len({c.access_token for c in second_batch}) == 1
    assert {c.version for c in second_batch} == {2}
    await provider.aclose()


@pytest.mark.asyncio
async def test_mock_auth_single_flight_under_10_concurrent_force_refresh_calls() -> None:
    clock = FakeEpochClock(1_700_000_000.0)
    provider = MockAuthProvider(
        token_ttl_sec=300.0,
        refresh_delay_sec=0.02,
        clock=clock,
    )

    initial = await provider.get_credential()
    assert initial.version == 1
    assert provider.refresh_count == 1

    # 10 concurrent callers observe 401 on initial credential and force refresh
    refreshed = await asyncio.gather(
        *(
            provider.get_credential(force_refresh=True, rejected_version=initial.version)
            for _ in range(10)
        )
    )
    assert provider.refresh_count == 2
    assert {c.version for c in refreshed} == {2}
    assert len({c.access_token for c in refreshed}) == 1

    # Even without rejected_version, 10 concurrent plain force_refresh calls collapse to 1
    refreshed_again = await asyncio.gather(
        *(provider.get_credential(force_refresh=True) for _ in range(10))
    )
    assert provider.refresh_count == 3
    assert {c.version for c in refreshed_again} == {3}
    await provider.aclose()


@pytest.mark.asyncio
async def test_mock_auth_delayed_401_from_stale_credential_does_not_refresh_newer() -> None:
    clock = FakeEpochClock(1_700_000_000.0)
    provider = MockAuthProvider(token_ttl_sec=300.0, clock=clock)

    stale = await provider.get_credential()
    assert stale.version == 1

    # Request B refreshes to v2
    newer = await provider.get_credential(force_refresh=True, rejected_version=stale.version)
    assert newer.version == 2
    assert provider.refresh_count == 2

    # Later, delayed 401 from Request A using stale v1 arrives -> must return v2 without refreshing
    reused = await provider.get_credential(force_refresh=True, rejected_credential=stale)
    assert reused.version == 2
    assert reused.access_token == newer.access_token
    assert provider.refresh_count == 2
    await provider.aclose()


@pytest.mark.asyncio
async def test_file_token_provider_reads_valid_and_reloads_updated_file(tmp_path: Path) -> None:
    clock = FakeEpochClock(1_700_000_000.0)
    token_file = tmp_path / "token.json"
    token_file.write_text(
        json.dumps({"access_token": "file-tok-1", "expires_at": 1_700_000_100.0}),
        encoding="utf-8",
    )

    provider = FileTokenAuthProvider(
        token_file_path=token_file,
        refresh_margin_sec=10.0,
        clock=clock,
    )
    cred1 = await provider.get_credential()
    assert cred1.access_token == "file-tok-1"
    assert cred1.version == 1

    # Token expires; external process updates the token file
    clock.advance(95.0)
    token_file.write_text(
        json.dumps({"access_token": "file-tok-2", "expires_at": "2023-11-14T22:20:00Z"}),
        encoding="utf-8",
    )
    cred2 = await provider.get_credential()
    assert cred2.access_token == "file-tok-2"
    assert cred2.version == 2
    await provider.aclose()


@pytest.mark.asyncio
async def test_file_token_provider_fails_closed_when_expired_or_rejected_without_refresher(
    tmp_path: Path,
) -> None:
    clock = FakeEpochClock(1_700_000_000.0)
    token_file = tmp_path / "token.json"
    token_file.write_text(
        json.dumps({"access_token": "expired-tok", "expires_at": 1_699_999_900.0}),
        encoding="utf-8",
    )

    provider = FileTokenAuthProvider(token_file_path=token_file, clock=clock)
    with pytest.raises(AuthExpiredError) as exc_info:
        await provider.get_credential()
    assert "expired-tok" not in str(exc_info.value)

    # Valid token rejected by upstream 401 while file still holds the same token -> fail closed
    token_file.write_text(
        json.dumps({"access_token": "same-rejected-tok", "expires_at": 1_700_001_000.0}),
        encoding="utf-8",
    )
    cred = await provider.get_credential()
    with pytest.raises(AuthRefreshError) as exc_info2:
        await provider.get_credential(force_refresh=True, rejected_credential=cred)
    assert "same-rejected-tok" not in str(exc_info2.value)
    await provider.aclose()


@pytest.mark.asyncio
async def test_file_token_provider_uses_injected_refresh_callback_boundary(tmp_path: Path) -> None:
    clock = FakeEpochClock(1_700_000_000.0)
    token_file = tmp_path / "token.json"
    token_file.write_text(
        json.dumps({"access_token": "old-file-tok", "expires_at": 1_699_999_900.0}),
        encoding="utf-8",
    )
    callback_calls = 0

    async def refresh_cb() -> AuthCredential:
        nonlocal callback_calls
        callback_calls += 1
        return AuthCredential(
            access_token="refreshed-by-callback",
            expires_at=clock() + 300.0,
        )

    provider = FileTokenAuthProvider(
        token_file_path=token_file,
        refresh_callback=refresh_cb,
        clock=clock,
    )
    cred = await provider.get_credential()
    assert callback_calls == 1
    assert cred.access_token == "refreshed-by-callback"
    await provider.aclose()


@pytest.mark.asyncio
async def test_file_token_provider_missing_or_malformed_file(tmp_path: Path) -> None:
    missing = FileTokenAuthProvider(token_file_path=tmp_path / "does-not-exist.json")
    with pytest.raises(AuthConfigurationError):
        await missing.get_credential()

    bad = tmp_path / "bad.json"
    bad.write_text("{not-valid-json", encoding="utf-8")
    provider = FileTokenAuthProvider(token_file_path=bad)
    with pytest.raises(AuthConfigurationError):
        await provider.get_credential()
