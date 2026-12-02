from __future__ import annotations

import json

import pytest

from app.adapters.base import ProtocolAdapterError
from app.adapters.openai_compat import OpenAICompatAdapter
from app.adapters.sse import SSEEvent


def test_adapter_bidirectional_model_mapping_and_ambiguity_rejection() -> None:
    adapter = OpenAICompatAdapter(
        model_map={
            "gpt-4o-mini": "upstream-chat-mini",
            "gpt-4o": "upstream-chat-pro",
        }
    )

    assert adapter.map_downstream_to_upstream_model("gpt-4o-mini") == "upstream-chat-mini"
    assert adapter.map_upstream_to_downstream_model("upstream-chat-mini") == "gpt-4o-mini"
    # Unmapped pass-through
    assert adapter.map_downstream_to_upstream_model("custom-model") == "custom-model"
    assert adapter.map_upstream_to_downstream_model("custom-model") == "custom-model"

    with pytest.raises(ProtocolAdapterError):
        OpenAICompatAdapter(model_map={"alias-a": "same-upstream", "alias-b": "same-upstream"})


def test_adapter_models_list_remaps_aliases_and_preserves_unknown_fields() -> None:
    adapter = OpenAICompatAdapter(
        model_map={"gpt-4o-mini": "upstream-chat-mini", "gpt-4o": "upstream-chat-pro"}
    )
    req = adapter.build_models_request()
    assert req.method == "GET"
    assert req.path == "/v1/models"

    upstream_resp = {
        "object": "list",
        "data": [
            {
                "id": "upstream-chat-mini",
                "object": "model",
                "created": 1700000000,
                "owned_by": "synthetic-mock",
                "capabilities": {"tools": True},
            },
            {
                "id": "unmapped-model",
                "object": "model",
                "created": 1700000001,
                "owned_by": "synthetic-mock",
            },
        ],
        "extra_meta": "keep-me",
    }

    parsed = adapter.parse_models_response(upstream_resp)
    assert parsed["object"] == "list"
    assert parsed["extra_meta"] == "keep-me"
    assert [m["id"] for m in parsed["data"]] == ["gpt-4o-mini", "unmapped-model"]
    assert parsed["data"][0]["capabilities"] == {"tools": True}


def test_adapter_chat_build_and_parse_preserves_tools_reasoning_usage_and_unknown_fields() -> None:
    adapter = OpenAICompatAdapter(model_map={"gpt-4o-mini": "upstream-chat-mini"})
    downstream_req = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "Check weather"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                },
            }
        ],
        "tool_choice": "auto",
        "temperature": 0.2,
        "seed": 42,
        "custom_vendor_flag": True,
    }

    upstream_req = adapter.build_chat_request(downstream_req)
    assert upstream_req.method == "POST"
    assert upstream_req.path == "/v1/chat/completions"
    assert upstream_req.json_body is not None
    assert upstream_req.json_body["model"] == "upstream-chat-mini"
    assert upstream_req.json_body["tools"] == downstream_req["tools"]
    assert upstream_req.json_body["tool_choice"] == "auto"
    assert upstream_req.json_body["seed"] == 42
    assert upstream_req.json_body["custom_vendor_flag"] is True
    # Original dict not mutated
    assert downstream_req["model"] == "gpt-4o-mini"

    upstream_resp = {
        "id": "chatcmpl-123",
        "object": "chat.completion",
        "created": 1700000010,
        "model": "upstream-chat-mini",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "Calling tool now.",
                    "reasoning_content": "Step 1: inspect city parameter.",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city":"Shanghai"}',
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {
            "prompt_tokens": 20,
            "completion_tokens": 15,
            "total_tokens": 35,
            "completion_tokens_details": {"reasoning_tokens": 5},
        },
        "system_fingerprint": "fp_mock_01",
    }

    parsed = adapter.parse_chat_response(upstream_resp, requested_model="gpt-4o-mini")
    assert parsed["model"] == "gpt-4o-mini"
    msg = parsed["choices"][0]["message"]
    assert msg["content"] == "Calling tool now."
    assert msg["reasoning_content"] == "Step 1: inspect city parameter."
    assert msg["tool_calls"][0]["function"]["arguments"] == '{"city":"Shanghai"}'
    assert parsed["usage"]["total_tokens"] == 35
    assert parsed["system_fingerprint"] == "fp_mock_01"


def test_adapter_stream_preserves_parallel_tool_call_deltas_and_reasoning_without_reemission() -> (
    None
):
    adapter = OpenAICompatAdapter(model_map={"gpt-4o-mini": "upstream-chat-mini"})
    raw_chunks = [
        {
            "id": "chatcmpl-s1",
            "object": "chat.completion.chunk",
            "created": 1700000020,
            "model": "upstream-chat-mini",
            "choices": [
                {"index": 0, "delta": {"role": "assistant", "reasoning_content": "Think "}}
            ],
        },
        {
            "id": "chatcmpl-s1",
            "object": "chat.completion.chunk",
            "created": 1700000020,
            "model": "upstream-chat-mini",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_0",
                                "type": "function",
                                "function": {"name": "get_weather", "arguments": '{"city":'},
                            }
                        ]
                    },
                }
            ],
        },
        {
            "id": "chatcmpl-s1",
            "object": "chat.completion.chunk",
            "created": 1700000020,
            "model": "upstream-chat-mini",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 1,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "get_time", "arguments": '{"tz":'},
                            }
                        ]
                    },
                }
            ],
        },
        {
            "id": "chatcmpl-s1",
            "object": "chat.completion.chunk",
            "created": 1700000020,
            "model": "upstream-chat-mini",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "function": {"arguments": '"Tokyo"}'}},
                            {"index": 1, "function": {"arguments": '"UTC"}'}},
                        ]
                    },
                }
            ],
        },
    ]

    arg_buffers: dict[int, list[str]] = {0: [], 1: []}
    reasoning_parts: list[str] = []
    for raw in raw_chunks:
        res = adapter.parse_chat_stream_event(
            SSEEvent(data=json.dumps(raw)), requested_model="gpt-4o-mini"
        )
        assert res.is_done is False
        assert res.chunk is not None
        assert res.chunk["model"] == "gpt-4o-mini"
        delta = res.chunk["choices"][0]["delta"]
        if "reasoning_content" in delta:
            reasoning_parts.append(delta["reasoning_content"])
        for tc in delta.get("tool_calls", []):
            arg_buffers[tc["index"]].append(tc["function"]["arguments"])

    assert "".join(reasoning_parts) == "Think "
    assert json.loads("".join(arg_buffers[0])) == {"city": "Tokyo"}
    assert json.loads("".join(arg_buffers[1])) == {"tz": "UTC"}

    done_res = adapter.parse_chat_stream_event(SSEEvent(data="[DONE]"))
    assert done_res.is_done is True
    assert done_res.chunk is None


def test_adapter_stream_rejects_malformed_json_and_upstream_error_events() -> None:
    adapter = OpenAICompatAdapter(model_map={"gpt-4o-mini": "upstream-chat-mini"})

    with pytest.raises(ProtocolAdapterError):
        adapter.parse_chat_stream_event(SSEEvent(data="{not-json"))

    with pytest.raises(ProtocolAdapterError):
        adapter.parse_chat_stream_event(
            SSEEvent(data=json.dumps({"error": {"message": "internal secret upstream trace"}}))
        )
