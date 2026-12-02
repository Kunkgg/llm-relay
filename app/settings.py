from __future__ import annotations

import json
from enum import StrEnum
from typing import Any
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_MODEL_MAP_JSON = '{"gpt-4o-mini":"upstream-chat-mini","gpt-4o":"upstream-chat-pro"}'


class AuthProviderType(StrEnum):
    MOCK = "mock"
    FILE = "file"
    CORP_SSO = "corp_sso"


class UpstreamMode(StrEnum):
    MOCK = "mock"
    HTTP = "http"


class LogLevel(StrEnum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class LogFormat(StrEnum):
    JSON = "json"
    TEXT = "text"


def parse_strict_model_map(raw_json: str) -> dict[str, str]:
    """Parse downstream->upstream model mapping strictly.

    Rejects:
    - invalid JSON or non-object top-level JSON
    - duplicate keys in the raw JSON object
    - non-string or empty/whitespace-only aliases or upstream IDs
    - duplicate upstream IDs (ambiguous reverse mapping for /v1/models)
    """

    def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate downstream model alias in MODEL_MAP_JSON: {key!r}")
            result[key] = value
        return result

    try:
        parsed = json.loads(raw_json, object_pairs_hook=_reject_duplicate_keys)
    except json.JSONDecodeError as exc:
        raise ValueError(f"MODEL_MAP_JSON must be valid JSON: {exc.msg}") from exc

    if not isinstance(parsed, dict):
        raise ValueError("MODEL_MAP_JSON must decode to a JSON object mapping alias -> upstream_id")

    normalized: dict[str, str] = {}
    seen_upstream: dict[str, str] = {}
    for alias, upstream_id in parsed.items():
        if not isinstance(alias, str) or not alias.strip():
            raise ValueError("MODEL_MAP_JSON keys must be non-empty strings")
        if not isinstance(upstream_id, str) or not upstream_id.strip():
            raise ValueError(f"MODEL_MAP_JSON value for alias {alias!r} must be a non-empty string")
        clean_alias = alias.strip()
        clean_upstream = upstream_id.strip()
        if clean_alias in normalized:
            raise ValueError(f"Duplicate normalized model alias: {clean_alias!r}")
        if clean_upstream in seen_upstream:
            other = seen_upstream[clean_upstream]
            raise ValueError(
                f"Ambiguous model map: aliases {other!r} and {clean_alias!r} "
                f"both map to upstream model {clean_upstream!r}"
            )
        normalized[clean_alias] = clean_upstream
        seen_upstream[clean_upstream] = clean_alias

    return normalized


class Settings(BaseSettings):
    """Application settings with offline-safe defaults and strict validation."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        hide_input_in_errors=True,
    )

    # Server binding (loopback only by default)
    host: str = Field(default="127.0.0.1")
    port: int = Field(default=8000, ge=1, le=65535)

    # Upstream & auth modes
    upstream_mode: UpstreamMode = Field(default=UpstreamMode.MOCK)
    upstream_base_url: str = Field(default="http://mock.upstream.local")
    auth_provider: AuthProviderType = Field(default=AuthProviderType.MOCK)

    # Token file / refresh settings
    token_file_path: str | None = Field(default=None)
    token_refresh_margin_sec: float = Field(default=60.0, ge=0.0)

    # Model mapping & /v1/models cache
    model_map_json: str = Field(default=DEFAULT_MODEL_MAP_JSON)
    models_cache_ttl_sec: float = Field(default=300.0, gt=0.0)
    models_cache_max_size: int = Field(default=32, ge=1)

    # HTTP client timeout
    upstream_timeout_sec: float = Field(default=60.0, gt=0.0)

    # Secrets (never printed in repr/str/safe_summary)
    corp_sso_username: SecretStr | None = Field(default=None, repr=False)
    corp_sso_password: SecretStr | None = Field(default=None, repr=False)
    downstream_api_key: SecretStr | None = Field(default=None, repr=False)

    # Logging
    log_level: LogLevel = Field(default=LogLevel.INFO)
    log_format: LogFormat = Field(default=LogFormat.JSON)
    log_file_path: str | None = Field(default=None)
    log_max_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    log_backup_count: int = Field(default=3, ge=0)
    log_payloads: bool = Field(default=False)
    log_max_value_len: int = Field(default=256, ge=16)

    @field_validator("host")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("HOST must be a non-empty string")
        return cleaned

    @field_validator("upstream_base_url")
    @classmethod
    def _validate_upstream_base_url(cls, value: str) -> str:
        cleaned = value.strip()
        parsed = urlparse(cleaned)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("UPSTREAM_BASE_URL must be a valid http:// or https:// URL with host")
        if parsed.username or parsed.password:
            raise ValueError("UPSTREAM_BASE_URL must not embed credentials in the URL")
        return cleaned.rstrip("/")

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("model_map_json")
    @classmethod
    def _validate_model_map_json(cls, value: str) -> str:
        parse_strict_model_map(value)
        return value

    @field_validator("downstream_api_key")
    @classmethod
    def _validate_downstream_api_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value()
        if not raw or not all(0x21 <= ord(ch) <= 0x7E for ch in raw):
            raise ValueError(
                "DOWNSTREAM_API_KEY must contain only non-empty visible ASCII characters "
                "(0x21-0x7E, no whitespace)"
            )
        return value

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> Settings:
        # Ensure parsed map is valid on every construction
        parse_strict_model_map(self.model_map_json)
        return self

    @property
    def model_map(self) -> dict[str, str]:
        """Downstream alias -> upstream model ID mapping."""
        return parse_strict_model_map(self.model_map_json)

    def safe_summary(self) -> dict[str, Any]:
        """Return a non-secret configuration summary safe for startup logs."""
        return {
            "host": self.host,
            "port": self.port,
            "upstream_mode": self.upstream_mode.value,
            "upstream_base_url": self.upstream_base_url,
            "auth_provider": self.auth_provider.value,
            "token_file_configured": bool(self.token_file_path),
            "token_refresh_margin_sec": self.token_refresh_margin_sec,
            "model_aliases": sorted(self.model_map.keys()),
            "models_cache_ttl_sec": self.models_cache_ttl_sec,
            "models_cache_max_size": self.models_cache_max_size,
            "upstream_timeout_sec": self.upstream_timeout_sec,
            "corp_sso_credentials_configured": bool(
                self.corp_sso_username and self.corp_sso_password
            ),
            "downstream_api_key_configured": bool(self.downstream_api_key),
            "log_level": self.log_level.value,
            "log_format": self.log_format.value,
            "log_file_configured": bool(self.log_file_path),
            "log_payloads": self.log_payloads,
        }

    def __str__(self) -> str:
        return f"Settings({self.safe_summary()})"
