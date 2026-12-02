from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx


class _MockSSEByteStream(httpx.AsyncByteStream):
    """Yields pre-framed SSE chunks incrementally without buffering as a single payload."""

    def __init__(self, frames: list[bytes]) -> None:
        self._frames = frames
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for frame in self._frames:
            yield frame

    async def aclose(self) -> None:
        self.closed = True


class MockUpstreamTransport(httpx.AsyncBaseTransport):
    """Deterministic offline httpx transport simulating an OpenAI-compatible upstream.

    Default `UPSTREAM_MODE=mock` uses this transport inside the exact same
    `UpstreamClient` -> `AuthProvider` -> `ProtocolAdapter` -> FastAPI pipeline as
    real `UPSTREAM_MODE=http`.
    """

    def __init__(
        self,
        *,
        upstream_models: list[str] | None = None,
        require_auth: bool = True,
    ) -> None:
        self._upstream_models = upstream_models or [
            "upstream-chat-mini",
            "upstream-chat-pro",
        ]
        self._require_auth = require_auth
        self.request_count = 0
        self.last_authorization: str | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.request_count += 1
        auth_header = request.headers.get("authorization")
        self.last_authorization = auth_header

        if self._require_auth and (not auth_header or not auth_header.startswith("Bearer ")):
            return httpx.Response(
                401,
                json={"error": {"message": "Missing Bearer token in mock upstream"}},
            )

        path = request.url.path
        if request.method == "GET" and path == "/v1/models":
            return self._handle_models()

        if request.method == "POST" and path == "/v1/chat/completions":
            body_bytes = await request.aread()
            try:
                payload = json.loads(body_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return httpx.Response(400, json={"error": {"message": "Invalid JSON"}})
            if not isinstance(payload, dict):
                return httpx.Response(400, json={"error": {"message": "Expected JSON object"}})
            return self._handle_chat(payload)

        return httpx.Response(404, json={"error": {"message": "Mock route not found"}})

    def _handle_models(self) -> httpx.Response:
        created = 1700000000
        data = [
            {
                "id": model_id,
                "object": "model",
                "created": created + idx,
                "owned_by": "synthetic-mock-upstream",
            }
            for idx, model_id in enumerate(self._upstream_models)
        ]
        return httpx.Response(200, json={"object": "list", "data": data})

    def _extract_last_user_text(self, payload: dict[str, Any]) -> str:
        messages = payload.get("messages")
        if not isinstance(messages, list):
            return ""
        for msg in reversed(messages):
            if isinstance(msg, dict) and msg.get("role") == "user":
                content = msg.get("content")
                if isinstance(content, str):
                    return content.strip()
        return ""

    def _select_mock_tools(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        tools = payload.get("tools")
        tool_choice = payload.get("tool_choice")
        if not isinstance(tools, list) or not tools or tool_choice == "none":
            return []

        selected: list[dict[str, Any]] = []
        if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
            wanted = tool_choice.get("function", {}).get("name")
            for t in tools:
                fn = t.get("function", {}) if isinstance(t, dict) else {}
                if fn.get("name") == wanted:
                    selected.append(t)
                    break
        if not selected:
            for t in tools[:2]:
                if isinstance(t, dict) and isinstance(t.get("function"), dict):
                    selected.append(t)
        return selected

    def _build_synthetic_tool_args(self, tool_def: dict[str, Any], index: int) -> str:
        fn = tool_def.get("function", {})
        params = fn.get("parameters", {})
        props = params.get("properties", {}) if isinstance(params, dict) else {}
        args: dict[str, Any] = {}
        if isinstance(props, dict) and props:
            for key, schema in props.items():
                prop_type = schema.get("type") if isinstance(schema, dict) else "string"
                if prop_type == "integer":
                    args[key] = index + 1
                elif prop_type == "number":
                    args[key] = float(index + 1)
                elif prop_type == "boolean":
                    args[key] = True
                else:
                    args[key] = f"synthetic_value_{index}"
        else:
            args = {"source": "synthetic_mock", "index": index}
        return json.dumps(args, ensure_ascii=False, separators=(",", ":"))

    def _handle_chat(self, payload: dict[str, Any]) -> httpx.Response:
        model = str(payload.get("model", self._upstream_models[0]))
        stream = bool(payload.get("stream", False))
        created = int(time.time())
        completion_id = f"chatcmpl-mock-{self.request_count}"
        user_text = self._extract_last_user_text(payload)
        preview = user_text[:40] if user_text else "empty prompt"
        selected_tools = self._select_mock_tools(payload)

        if not stream:
            return self._build_nonstream_chat(
                completion_id=completion_id,
                created=created,
                model=model,
                preview=preview,
                selected_tools=selected_tools,
            )

        return self._build_stream_chat(
            completion_id=completion_id,
            created=created,
            model=model,
            preview=preview,
            selected_tools=selected_tools,
        )

    def _build_nonstream_chat(
        self,
        *,
        completion_id: str,
        created: int,
        model: str,
        preview: str,
        selected_tools: list[dict[str, Any]],
    ) -> httpx.Response:
        reasoning_text = f"Synthetic mock reasoning: parsed prompt preview ({preview!r}) offline."
        if selected_tools:
            tool_calls = []
            for idx, tool_def in enumerate(selected_tools):
                fn_name = str(tool_def["function"].get("name", f"mock_tool_{idx}"))
                tool_calls.append(
                    {
                        "id": f"call_mock_{self.request_count}_{idx}",
                        "type": "function",
                        "function": {
                            "name": fn_name,
                            "arguments": self._build_synthetic_tool_args(tool_def, idx),
                        },
                    }
                )
            message: dict[str, Any] = {
                "role": "assistant",
                "content": None,
                "reasoning_content": reasoning_text,
                "tool_calls": tool_calls,
            }
            finish_reason = "tool_calls"
        else:
            message = {
                "role": "assistant",
                "content": (
                    f"[synthetic-mock] Deterministic offline reply from {model} "
                    f"for prompt: {preview}"
                ),
                "reasoning_content": reasoning_text,
            }
            finish_reason = "stop"

        body = {
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": finish_reason,
                }
            ],
            "usage": {
                "prompt_tokens": 16,
                "completion_tokens": 24,
                "total_tokens": 40,
            },
        }
        return httpx.Response(200, json=body)

    def _build_stream_chat(
        self,
        *,
        completion_id: str,
        created: int,
        model: str,
        preview: str,
        selected_tools: list[dict[str, Any]],
    ) -> httpx.Response:
        def _frame(delta: dict[str, Any], finish_reason: str | None = None) -> bytes:
            chunk = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "delta": delta,
                        "finish_reason": finish_reason,
                    }
                ],
            }
            encoded = json.dumps(chunk, ensure_ascii=False, separators=(",", ":"))
            return f"data: {encoded}\n\n".encode()

        frames: list[bytes] = [
            _frame({"role": "assistant", "reasoning_content": "Synthetic mock reasoning: "}),
            _frame({"reasoning_content": f"handling {preview!r} offline."}),
        ]

        if selected_tools:
            # Emit parallel tool calls with incremental arguments split across multiple frames
            arg_slices: list[tuple[int, str, str, str]] = []
            for idx, tool_def in enumerate(selected_tools):
                fn_name = str(tool_def["function"].get("name", f"mock_tool_{idx}"))
                call_id = f"call_mock_{self.request_count}_{idx}"
                full_args = self._build_synthetic_tool_args(tool_def, idx)
                split_at = max(1, len(full_args) // 2)
                part1, part2 = full_args[:split_at], full_args[split_at:]
                arg_slices.append((idx, call_id, fn_name, part2))
                frames.append(
                    _frame(
                        {
                            "tool_calls": [
                                {
                                    "index": idx,
                                    "id": call_id,
                                    "type": "function",
                                    "function": {"name": fn_name, "arguments": part1},
                                }
                            ]
                        }
                    )
                )

            # Emit second incremental argument fragment for each tool call
            for idx, _call_id, _fn_name, part2 in arg_slices:
                if part2:
                    frames.append(
                        _frame(
                            {
                                "tool_calls": [
                                    {
                                        "index": idx,
                                        "function": {"arguments": part2},
                                    }
                                ]
                            }
                        )
                    )
            frames.append(_frame({}, finish_reason="tool_calls"))
        else:
            frames.append(_frame({"content": "[synthetic-mock] "}))
            frames.append(_frame({"content": f"Streaming offline reply from {model}: "}))
            frames.append(_frame({"content": preview}))
            frames.append(_frame({}, finish_reason="stop"))

        frames.append(b"data: [DONE]\n\n")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_MockSSEByteStream(frames),
        )
