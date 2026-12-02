from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from app.adapters.sse import SSEEvent


class ProtocolAdapterError(Exception):
    """Safe error raised when upstream/downstream protocol translation fails."""

    def __init__(self, message: str, *, code: str = "protocol_adapter_error") -> None:
        super().__init__(message)
        self.safe_message = message
        self.code = code


@dataclass(frozen=True, slots=True)
class UpstreamRequest:
    """Protocol-neutral upstream HTTP request descriptor."""

    method: str
    path: str
    params: dict[str, str] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    json_body: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class StreamParseResult:
    """Result of parsing a single upstream SSE event."""

    is_done: bool = False
    chunk: dict[str, Any] | None = None


class ProtocolAdapter(ABC):
    """Injectable contract separating downstream OpenAI protocol from upstream schemas."""

    @abstractmethod
    def map_downstream_to_upstream_model(self, model: str) -> str:
        """Translate a downstream OpenAI model alias to an upstream model identifier."""

    @abstractmethod
    def map_upstream_to_downstream_model(self, model: str) -> str:
        """Translate an upstream model identifier back to a downstream alias."""

    @abstractmethod
    def build_models_request(self) -> UpstreamRequest:
        """Construct the upstream request for listing models."""

    @abstractmethod
    def parse_models_response(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Translate upstream model listing payload into OpenAI `/v1/models` format."""

    @abstractmethod
    def build_chat_request(self, payload: dict[str, Any]) -> UpstreamRequest:
        """Translate an OpenAI `/v1/chat/completions` payload into an upstream request."""

    @abstractmethod
    def parse_chat_response(
        self,
        payload: dict[str, Any],
        *,
        requested_model: str | None = None,
    ) -> dict[str, Any]:
        """Translate a non-streaming upstream chat payload into OpenAI format."""

    @abstractmethod
    def parse_chat_stream_event(
        self,
        event: SSEEvent,
        *,
        requested_model: str | None = None,
    ) -> StreamParseResult:
        """Translate a single upstream SSE event into an OpenAI chunk or `[DONE]`."""
