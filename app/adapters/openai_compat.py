from __future__ import annotations

import copy
import json
from typing import Any

from app.adapters.base import (
    ProtocolAdapter,
    ProtocolAdapterError,
    StreamParseResult,
    UpstreamRequest,
)
from app.adapters.sse import SSEEvent


class OpenAICompatAdapter(ProtocolAdapter):
    """Default OpenAI-compatible ProtocolAdapter with strict bidirectional model mapping.

    Preserves:
    - `tools`, `tool_choice`, and `tool_calls` (including parallel tool calls & indices)
    - `reasoning_content` separate from `content` (pass-through only, never merged)
    - `usage` and unknown OpenAI-compatible request/response fields
    """

    def __init__(
        self,
        *,
        model_map: dict[str, str] | None = None,
        models_path: str = "/v1/models",
        chat_completions_path: str = "/v1/chat/completions",
    ) -> None:
        self._models_path = models_path
        self._chat_completions_path = chat_completions_path
        self._downstream_to_upstream: dict[str, str] = {}
        self._upstream_to_downstream: dict[str, str] = {}

        for alias, upstream_id in (model_map or {}).items():
            clean_alias = alias.strip()
            clean_upstream = upstream_id.strip()
            if not clean_alias or not clean_upstream:
                raise ProtocolAdapterError(
                    "Model mapping keys and values must be non-empty strings.",
                    code="invalid_model_map",
                )
            if clean_upstream in self._upstream_to_downstream:
                existing = self._upstream_to_downstream[clean_upstream]
                raise ProtocolAdapterError(
                    f"Ambiguous model mapping: aliases {existing!r} and {clean_alias!r} "
                    f"both map to upstream model {clean_upstream!r}.",
                    code="ambiguous_model_map",
                )
            self._downstream_to_upstream[clean_alias] = clean_upstream
            self._upstream_to_downstream[clean_upstream] = clean_alias

    def map_downstream_to_upstream_model(self, model: str) -> str:
        return self._downstream_to_upstream.get(model, model)

    def map_upstream_to_downstream_model(self, model: str) -> str:
        return self._upstream_to_downstream.get(model, model)

    def build_models_request(self) -> UpstreamRequest:
        return UpstreamRequest(method="GET", path=self._models_path)

    def parse_models_response(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise ProtocolAdapterError(
                "Upstream models response did not contain a valid 'data' list.",
                code="invalid_upstream_models",
            )
        translated = copy.deepcopy(payload)
        translated.setdefault("object", "list")
        remapped_items: list[Any] = []
        for item in translated["data"]:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                item["id"] = self.map_upstream_to_downstream_model(item["id"])
                item.setdefault("object", "model")
            remapped_items.append(item)
        translated["data"] = remapped_items
        return translated

    def build_chat_request(self, payload: dict[str, Any]) -> UpstreamRequest:
        model = payload.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ProtocolAdapterError(
                "Chat completion request must specify a non-empty string 'model'.",
                code="invalid_request",
            )
        outbound = copy.deepcopy(payload)
        outbound["model"] = self.map_downstream_to_upstream_model(model)
        return UpstreamRequest(
            method="POST",
            path=self._chat_completions_path,
            json_body=outbound,
        )

    def parse_chat_response(
        self,
        payload: dict[str, Any],
        *,
        requested_model: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ProtocolAdapterError(
                "Upstream chat response must be a JSON object.",
                code="invalid_upstream_response",
            )
        if "error" in payload:
            raise ProtocolAdapterError(
                "Upstream chat response returned an error payload.",
                code="upstream_error",
            )
        if not isinstance(payload.get("choices"), list):
            raise ProtocolAdapterError(
                "Upstream chat response is missing a valid 'choices' list.",
                code="invalid_upstream_response",
            )

        translated = copy.deepcopy(payload)
        upstream_model = translated.get("model")
        if isinstance(upstream_model, str) and upstream_model:
            translated["model"] = self.map_upstream_to_downstream_model(upstream_model)
        elif requested_model is not None:
            translated["model"] = requested_model
        return translated

    def parse_chat_stream_event(
        self,
        event: SSEEvent,
        *,
        requested_model: str | None = None,
    ) -> StreamParseResult:
        raw_data = event.data.strip()
        if raw_data == "[DONE]":
            return StreamParseResult(is_done=True, chunk=None)

        if event.event == "error":
            raise ProtocolAdapterError(
                "Upstream stream emitted an error event.",
                code="upstream_stream_error",
            )

        try:
            parsed = json.loads(raw_data)
        except json.JSONDecodeError as exc:
            raise ProtocolAdapterError(
                "Upstream stream emitted malformed SSE JSON.",
                code="malformed_sse_event",
            ) from exc

        if not isinstance(parsed, dict):
            raise ProtocolAdapterError(
                "Upstream stream SSE payload must be a JSON object.",
                code="malformed_sse_event",
            )

        if "error" in parsed:
            raise ProtocolAdapterError(
                "Upstream stream reported an error payload.",
                code="upstream_stream_error",
            )

        upstream_model = parsed.get("model")
        if isinstance(upstream_model, str) and upstream_model:
            parsed["model"] = self.map_upstream_to_downstream_model(upstream_model)
        elif requested_model is not None:
            parsed["model"] = requested_model

        return StreamParseResult(is_done=False, chunk=parsed)
