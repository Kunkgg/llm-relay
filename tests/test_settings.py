from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.settings import AuthProviderType, LogFormat, Settings, UpstreamMode


def test_settings_default_offline_and_loopback() -> None:
    settings = Settings(_env_file=None)

    assert settings.host == "127.0.0.1"
    assert settings.port == 8000
    assert settings.upstream_mode is UpstreamMode.MOCK
    assert settings.auth_provider is AuthProviderType.MOCK
    assert settings.log_payloads is False
    assert settings.corp_sso_username is None
    assert settings.corp_sso_password is None
    assert settings.downstream_api_key is None
    assert settings.model_map == {
        "gpt-4o-mini": "upstream-chat-mini",
        "gpt-4o": "upstream-chat-pro",
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("auth_provider", "oauth2_magic"),
        ("upstream_mode", "grpc"),
        ("log_level", "VERBOSE"),
        ("log_format", "xml"),
    ],
)
def test_settings_rejects_invalid_enums(field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{field: value})


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "mock.upstream.local",
        "ftp://example.com",
        "http://",
        "https:///path-only",
    ],
)
def test_settings_rejects_invalid_upstream_url(bad_url: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, upstream_base_url=bad_url)


@pytest.mark.parametrize(
    "bad_map",
    [
        "not-json",
        '["a", "b"]',
        '{"": "upstream-1"}',
        '{"alias-1": ""}',
        '{"alias-1": 123}',
        '{"dup": "up-1", "dup": "up-2"}',
        '{"alias-1": "same-up", "alias-2": "same-up"}',
    ],
)
def test_settings_rejects_invalid_or_ambiguous_model_map(bad_map: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, model_map_json=bad_map)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"port": 0},
        {"port": 65536},
        {"upstream_timeout_sec": 0},
        {"upstream_timeout_sec": -5},
        {"models_cache_ttl_sec": 0},
        {"models_cache_max_size": 0},
        {"token_refresh_margin_sec": -1},
        {"log_max_bytes": 0},
        {"log_backup_count": -1},
        {"log_max_value_len": 8},
    ],
)
def test_settings_rejects_invalid_numeric_bounds(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **kwargs)


def test_settings_never_prints_secrets() -> None:
    settings = Settings(
        _env_file=None,
        corp_sso_username="secret-user-999",
        corp_sso_password="super-secret-password-999",
        downstream_api_key="sk-local-secret-999",
        log_format=LogFormat.TEXT,
    )

    rendered = f"{settings!r}\n{settings!s}\n{settings.safe_summary()}"
    assert "secret-user-999" not in rendered
    assert "super-secret-password-999" not in rendered
    assert "sk-local-secret-999" not in rendered
    assert settings.safe_summary()["downstream_api_key_configured"] is True
    assert settings.safe_summary()["corp_sso_credentials_configured"] is True


@pytest.mark.parametrize(
    "bad_key",
    [
        "",
        "   ",
        "sk-secret-密钥-unicode",
        "sk-has space",
        "sk-has\ttab",
        "sk-has\nnewline",
        "sk-has-\x7f-del",
    ],
)
def test_settings_rejects_invalid_downstream_api_key_without_echoing_secret(bad_key: str) -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None, downstream_api_key=bad_key)

    err_text = str(exc_info.value)
    assert "DOWNSTREAM_API_KEY" in err_text
    assert "ASCII" in err_text
    if bad_key.strip():
        assert bad_key not in err_text


def test_settings_accepts_visible_ascii_downstream_api_key() -> None:
    settings = Settings(_env_file=None, downstream_api_key="sk-local_Key.123!~")
    assert settings.downstream_api_key is not None
    assert settings.downstream_api_key.get_secret_value() == "sk-local_Key.123!~"
