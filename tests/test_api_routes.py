from __future__ import annotations

import asyncio
import io
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

from app.adapters.sse import SSEParser
from app.auth.mock import MockAuthProvider
from app.logging_setup import get_request_id
from app.main import create_app
from app.settings import LogFormat, Settings


@asynccontextmanager
async def _client_for_app(app) -> AsyncIterator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client


@pytest.mark.asyncio
async def test_health_and_models_cache_with_default_mock_mode() -> None:
    log_stream = io.StringIO()
    settings = Settings(
        _env_file=None,
        corp_sso_password="do-not-leak-password",
        downstream_api_key="sk-local-guard",
        log_format=LogFormat.JSON,
    )
    app = create_app(settings=settings, log_stream=log_stream)

    async with _client_for_app(app) as client:
        # /health requires no API key and never leaks secrets
        health = await client.get("/health", headers={"X-Request-Id": "req-health-1"})
        assert health.status_code == 200
        assert health.headers["x-request-id"] == "req-health-1"
        body_text = health.text
        assert health.json()["status"] == "ok"
        assert "do-not-leak-password" not in body_text
        assert "sk-local-guard" not in body_text

        # /v1/models enforces DOWNSTREAM_API_KEY when configured
        unauth = await client.get("/v1/models")
        assert unauth.status_code == 401
        assert "x-request-id" in unauth.headers

        wrong = await client.get("/v1/models", headers={"Authorization": "Bearer wrong-key"})
        assert wrong.status_code == 401

        auth_headers = {"Authorization": "Bearer sk-local-guard", "X-Request-Id": "req-models-1"}
        resp1 = await client.get("/v1/models", headers=auth_headers)
        assert resp1.status_code == 200
        assert resp1.headers["x-request-id"] == "req-models-1"
        models = resp1.json()
        assert models["object"] == "list"
        assert [m["id"] for m in models["data"]] == ["gpt-4o-mini", "gpt-4o"]

        # Second call hits TTLCache without calling upstream again
        upstream_calls_before = app.state.relay.upstream_transport.request_count
        resp2 = await client.get("/v1/models", headers=auth_headers)
        assert resp2.status_code == 200
        assert resp2.json() == models
        assert app.state.relay.upstream_transport.request_count == upstream_calls_before

    # Request ID contextvar was reset cleanly after request
    assert get_request_id() == "-"
    # Logs never leaked secrets
    logs = log_stream.getvalue()
    assert "do-not-leak-password" not in logs
    assert "sk-local-guard" not in logs


@pytest.mark.asyncio
async def test_chat_completions_nonstream_text_reasoning_tools_and_log_safety() -> None:
    log_stream = io.StringIO()
    settings = Settings(_env_file=None, log_format=LogFormat.JSON, log_payloads=False)
    app = create_app(settings=settings, log_stream=log_stream)

    async with _client_for_app(app) as client:
        # 1. Standard text + reasoning_content + extra field pass-through
        resp = await client.post(
            "/v1/chat/completions",
            headers={
                "X-Request-Id": "req-chat-1",
                "Authorization": "Bearer downstream-must-not-overwrite-upstream",
            },
            json={
                "model": "gpt-4o-mini",
                "messages": [{"role": "user", "content": "SECRET_PROMPT_DO_NOT_LOG"}],
                "temperature": 0.1,
                "seed": 7,
            },
        )
        assert resp.status_code == 200
        assert resp.headers["x-request-id"] == "req-chat-1"
        data = resp.json()
        assert data["model"] == "gpt-4o-mini"
        msg = data["choices"][0]["message"]
        assert "synthetic" in msg["content"].lower() or "mock" in msg["content"].lower()
        assert msg["reasoning_content"]
        assert msg["reasoning_content"] != msg["content"]
        assert data["usage"]["total_tokens"] > 0
        # Upstream must receive provider mock token, not downstream Authorization header
        last_auth = app.state.relay.upstream_transport.last_authorization
        assert last_auth is not None
        assert last_auth.startswith("Bearer mock-token-")
        assert "downstream-must-not-overwrite-upstream" not in last_auth

        # 2. Tool call response when tools are supplied
        tool_resp = await client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o",
                "messages": [{"role": "user", "content": "Run weather and time tools"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "get_weather",
                            "description": "SECRET_TOOL_DESC",
                            "parameters": {
                                "type": "object",
                                "properties": {"city": {"type": "string"}},
                            },
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "get_time",
                            "parameters": {
                                "type": "object",
                                "properties": {"tz": {"type": "string"}},
                            },
                        },
                    },
                ],
                "tool_choice": "auto",
            },
        )
        assert tool_resp.status_code == 200
        tdata = tool_resp.json()
        assert tdata["model"] == "gpt-4o"
        choice = tdata["choices"][0]
        assert choice["finish_reason"] == "tool_calls"
        tool_calls = choice["message"]["tool_calls"]
        assert len(tool_calls) == 2
        assert tool_calls[0]["function"]["name"] == "get_weather"
        assert tool_calls[1]["function"]["name"] == "get_time"
        assert isinstance(json.loads(tool_calls[0]["function"]["arguments"]), dict)

        # 3. Validation error returns safe OpenAI-style 4xx with X-Request-Id
        bad_req = await client.post(
            "/v1/chat/completions",
            headers={"X-Request-Id": "req-bad-422"},
            json={"model": "gpt-4o-mini"},  # missing messages
        )
        assert bad_req.status_code == 422
        assert bad_req.headers["x-request-id"] == "req-bad-422"
        err_json = bad_req.json()
        assert err_json["error"]["request_id"] == "req-bad-422"
        assert err_json["error"]["type"] == "invalid_request_error"

    logs = log_stream.getvalue()
    assert "SECRET_PROMPT_DO_NOT_LOG" not in logs
    assert "SECRET_TOOL_DESC" not in logs
    assert "downstream-must-not-overwrite-upstream" not in logs


@pytest.mark.asyncio
async def test_chat_completions_sse_text_reasoning_and_parallel_tools() -> None:
    settings = Settings(_env_file=None)
    app = create_app(settings=settings)

    async with _client_for_app(app) as client:
        # Stream with text + reasoning_content
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            headers={"X-Request-Id": "req-sse-text"},
            json={
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": "Hello SSE"}],
            },
        ) as resp:
            assert resp.status_code == 200
            assert resp.headers["x-request-id"] == "req-sse-text"
            assert resp.headers["content-type"].startswith("text/event-stream")
            raw_bytes = await resp.aread()

        parser = SSEParser()
        events = parser.feed(raw_bytes) + parser.finish()
        done_events = [e for e in events if e.data.strip() == "[DONE]"]
        assert len(done_events) == 1
        reasoning = []
        content = []
        for ev in events:
            if ev.data.strip() == "[DONE]":
                continue
            chunk = json.loads(ev.data)
            assert chunk["model"] == "gpt-4o-mini"
            delta = chunk["choices"][0]["delta"]
            if delta.get("reasoning_content"):
                reasoning.append(delta["reasoning_content"])
            if delta.get("content"):
                content.append(delta["content"])
        assert "".join(reasoning)
        assert "".join(content)
        assert "".join(reasoning) != "".join(content)

        # Stream with parallel tool calls (verify incremental args, no duplicate re-emission)
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "gpt-4o",
                "stream": True,
                "messages": [{"role": "user", "content": "Call two tools"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {"name": "tool_alpha", "parameters": {"type": "object"}},
                    },
                    {
                        "type": "function",
                        "function": {"name": "tool_beta", "parameters": {"type": "object"}},
                    },
                ],
            },
        ) as resp2:
            assert resp2.status_code == 200
            raw_bytes2 = await resp2.aread()

        parser2 = SSEParser()
        events2 = parser2.feed(raw_bytes2) + parser2.finish()
        assert sum(1 for e in events2 if e.data.strip() == "[DONE]") == 1
        arg_parts: dict[int, list[str]] = {0: [], 1: []}
        names: dict[int, str] = {}
        for ev in events2:
            if ev.data.strip() == "[DONE]":
                continue
            chunk = json.loads(ev.data)
            delta = chunk["choices"][0]["delta"]
            for tc in delta.get("tool_calls", []):
                idx = tc["index"]
                fn = tc.get("function", {})
                if fn.get("name"):
                    names[idx] = fn["name"]
                if "arguments" in fn:
                    arg_parts[idx].append(fn["arguments"])
        assert names == {0: "tool_alpha", 1: "tool_beta"}
        # Each tool's arguments arrived in multiple incremental chunks and parse cleanly once
        assert len(arg_parts[0]) >= 2
        assert len(arg_parts[1]) >= 2
        assert isinstance(json.loads("".join(arg_parts[0])), dict)
        assert isinstance(json.loads("".join(arg_parts[1])), dict)


@pytest.mark.asyncio
async def test_stream_pre_stream_401_retry_and_midstream_malformed_sse_handling() -> None:
    # 1. Pre-stream 401 exhaustion must return HTTP 401 JSON (NOT HTTP 200 SSE)
    def always_401(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="SECRET_UPSTREAM_AUTH_RAW_BODY")

    app_401 = create_app(
        settings=Settings(_env_file=None),
        auth_provider=MockAuthProvider(),
        upstream_transport=httpx.MockTransport(always_401),
    )
    async with _client_for_app(app_401) as client:
        resp = await client.post(
            "/v1/chat/completions",
            headers={"X-Request-Id": "req-pre-401"},
            json={
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert resp.status_code == 401
        assert resp.headers["x-request-id"] == "req-pre-401"
        assert "SECRET_UPSTREAM_AUTH_RAW_BODY" not in resp.text
        assert resp.json()["error"]["code"] == "upstream_auth_failed"

    # 2. Mid-stream malformed SSE must emit safe SSE error + [DONE] once, never retry, and close
    closed_flag = False
    attempts = 0

    class MalformedAfterOneChunk(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield (
                b'data: {"id":"c1","object":"chat.completion.chunk","created":1,'
                b'"model":"upstream-chat-mini","choices":[{"index":0,"delta":{"content":"Hi"}}]}\n\n'
            )
            yield b"data: {malformed-json-SECRET-UPSTREAM-TRACE\n\n"

        async def aclose(self) -> None:
            nonlocal closed_flag
            closed_flag = True

    def malformed_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=MalformedAfterOneChunk(),
        )

    app_malformed = create_app(
        settings=Settings(_env_file=None),
        auth_provider=MockAuthProvider(),
        upstream_transport=httpx.MockTransport(malformed_handler),
    )
    async with _client_for_app(app_malformed) as client:
        resp2 = await client.post(
            "/v1/chat/completions",
            headers={"X-Request-Id": "req-mid-err"},
            json={
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert resp2.status_code == 200
        assert "SECRET-UPSTREAM-TRACE" not in resp2.text
        parser = SSEParser()
        events = parser.feed(resp2.content) + parser.finish()
        assert attempts == 1  # Never retried after partial content was sent
        assert closed_flag is True
        assert sum(1 for e in events if e.data.strip() == "[DONE]") == 1
        non_done = [json.loads(e.data) for e in events if e.data.strip() != "[DONE]"]
        assert non_done[0]["choices"][0]["delta"]["content"] == "Hi"
        assert "error" in non_done[1]
        assert non_done[1]["error"]["request_id"] == "req-mid-err"


@pytest.mark.asyncio
async def test_stream_disconnect_midstream_read_error_and_single_done_invariant() -> None:
    # 1. Mid-stream ReadError emits safe SSE error + [DONE] once and closes upstream
    read_err_closed = False

    class ReadErrorStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield (
                b'data: {"id":"c2","object":"chat.completion.chunk","created":1,'
                b'"model":"upstream-chat-mini","choices":[{"index":0,"delta":{"content":"Part"}}]}\n\n'
            )
            raise httpx.ReadError("raw tcp disconnect secret-host-10.0.0.1")

        async def aclose(self) -> None:
            nonlocal read_err_closed
            read_err_closed = True

    app_read_err = create_app(
        settings=Settings(_env_file=None),
        auth_provider=MockAuthProvider(),
        upstream_transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=ReadErrorStream(),
            )
        ),
    )
    async with _client_for_app(app_read_err) as client:
        resp = await client.post(
            "/v1/chat/completions",
            headers={"X-Request-Id": "req-read-err"},
            json={
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert resp.status_code == 200
        assert "secret-host-10.0.0.1" not in resp.text
        parser = SSEParser()
        events = parser.feed(resp.content) + parser.finish()
        assert read_err_closed is True
        assert sum(1 for e in events if e.data.strip() == "[DONE]") == 1
        payloads = [json.loads(e.data) for e in events if e.data.strip() != "[DONE]"]
        assert payloads[0]["choices"][0]["delta"]["content"] == "Part"
        assert "error" in payloads[1]

    # 2. Upstream emitting duplicate [DONE] still yields [DONE] exactly once downstream
    dup_done_stream = (
        b'data: {"id":"c3","object":"chat.completion.chunk","created":1,'
        b'"model":"upstream-chat-mini","choices":[{"index":0,"delta":{"content":"Ok"}}]}\n\n'
        b"data: [DONE]\n\n"
        b"data: [DONE]\n\n"
    )
    app_dup = create_app(
        settings=Settings(_env_file=None),
        auth_provider=MockAuthProvider(),
        upstream_transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=dup_done_stream,
            )
        ),
    )
    async with _client_for_app(app_dup) as client:
        resp2 = await client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        parser2 = SSEParser()
        events2 = parser2.feed(resp2.content) + parser2.finish()
        assert sum(1 for e in events2 if e.data.strip() == "[DONE]") == 1

    # 3. Early client disconnect closes upstream stream
    disconnect_closed = False

    class InfiniteStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for idx in range(20):
                yield (
                    f'data: {{"id":"c4","object":"chat.completion.chunk","created":1,'
                    f'"model":"upstream-chat-mini","choices":[{{"index":0,"delta":{{"content":"{idx}"}}}}]}}\n\n'
                ).encode()

        async def aclose(self) -> None:
            nonlocal disconnect_closed
            disconnect_closed = True

    app_disc = create_app(
        settings=Settings(_env_file=None),
        auth_provider=MockAuthProvider(),
        upstream_transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=InfiniteStream(),
            )
        ),
    )
    async with _client_for_app(app_disc) as client:
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        ) as resp3:
            async for _chunk in resp3.aiter_bytes():
                break
        assert disconnect_closed is True


@pytest.mark.asyncio
async def test_stream_pre_stream_401_retry_succeeds_and_fail_closed_auth_modes() -> None:
    # 1. Pre-stream 401 retries once and succeeds transparently before sending HTTP 200 SSE
    seen_auth: list[str | None] = []

    def retry_then_sse(request: httpx.Request) -> httpx.Response:
        auth_val = request.headers.get("authorization")
        seen_auth.append(auth_val)
        if auth_val == "Bearer sretry-v1":
            return httpx.Response(401, text="RAW_401_RETRY_BODY")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                b'data: {"id":"ok-1","object":"chat.completion.chunk","created":1,'
                b'"model":"upstream-chat-mini","choices":[{"index":0,"delta":{"content":"Recovered"}}]}\n\n'
                b"data: [DONE]\n\n"
            ),
        )

    app_retry = create_app(
        settings=Settings(_env_file=None),
        auth_provider=MockAuthProvider(token_prefix="sretry"),
        upstream_transport=httpx.MockTransport(retry_then_sse),
    )
    async with _client_for_app(app_retry) as client:
        resp = await client.post(
            "/v1/chat/completions",
            headers={"X-Request-Id": "req-pre-retry-ok"},
            json={
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": "retry stream"}],
            },
        )
        assert resp.status_code == 200
        assert resp.headers["x-request-id"] == "req-pre-retry-ok"
        assert seen_auth == ["Bearer sretry-v1", "Bearer sretry-v2"]
        parser = SSEParser()
        events = parser.feed(resp.content) + parser.finish()
        assert sum(1 for e in events if e.data.strip() == "[DONE]") == 1
        assert json.loads(events[0].data)["choices"][0]["delta"]["content"] == "Recovered"

    # 2. AUTH_PROVIDER=corp_sso without injected client fails closed with 501 (no credential leak)
    app_sso = create_app(
        settings=Settings(
            _env_file=None,
            auth_provider="corp_sso",
            corp_sso_username="u-secret",
            corp_sso_password="p-secret",
        )
    )
    async with _client_for_app(app_sso) as client:
        resp_sso = await client.get("/v1/models", headers={"X-Request-Id": "req-sso-501"})
        assert resp_sso.status_code == 501
        assert resp_sso.headers["x-request-id"] == "req-sso-501"
        assert "u-secret" not in resp_sso.text
        assert "p-secret" not in resp_sso.text
        assert resp_sso.json()["error"]["code"] == "auth_not_implemented"

    # 3. AUTH_PROVIDER=file without TOKEN_FILE_PATH fails closed with 500 config error
    app_file = create_app(
        settings=Settings(
            _env_file=None,
            auth_provider="file",
            token_file_path=None,
        )
    )
    async with _client_for_app(app_file) as client:
        resp_file = await client.get("/v1/models", headers={"X-Request-Id": "req-file-500"})
        assert resp_file.status_code == 500
        assert resp_file.headers["x-request-id"] == "req-file-500"
        assert resp_file.json()["error"]["code"] == "auth_configuration_error"


@pytest.mark.asyncio
async def test_raw_asgi_disconnect_shields_async_upstream_stream_cleanup() -> None:
    first_frame_sent = asyncio.Event()
    disconnect_now = asyncio.Event()
    upstream_block = asyncio.Event()
    close_started = False
    close_finished = False

    class BlockingAsyncCleanupStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield (
                b'data: {"id":"c-raw","object":"chat.completion.chunk","created":1,'
                b'"model":"upstream-chat-mini","choices":[{"index":0,"delta":{"content":"First"}}]}\n\n'
            )
            await upstream_block.wait()

        async def aclose(self) -> None:
            nonlocal close_started, close_finished
            close_started = True
            # Real async checkpoint: unshielded cancellation aborts here before finishing
            await asyncio.sleep(0.02)
            close_finished = True

    app = create_app(
        settings=Settings(_env_file=None),
        auth_provider=MockAuthProvider(),
        upstream_transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=BlockingAsyncCleanupStream(),
            )
        ),
    )

    body_bytes = json.dumps(
        {
            "model": "gpt-4o-mini",
            "stream": True,
            "messages": [{"role": "user", "content": "disconnect mid-stream"}],
        }
    ).encode("utf-8")

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-request-id", b"req-raw-disc"),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8000),
    }

    body_delivered = False
    status_code: int | None = None
    sent_chunks: list[bytes] = []

    async def receive() -> dict[str, Any]:
        nonlocal body_delivered
        if not body_delivered:
            body_delivered = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        await disconnect_now.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
        elif message["type"] == "http.response.body":
            chunk = message.get("body", b"")
            if chunk:
                sent_chunks.append(chunk)
                if b"First" in chunk and not first_frame_sent.is_set():
                    first_frame_sent.set()
                    disconnect_now.set()

    async with app.router.lifespan_context(app):
        await asyncio.wait_for(app(scope, receive, send), timeout=5.0)

    assert status_code == 200
    assert any(b"First" in c for c in sent_chunks)
    assert close_started is True
    assert close_finished is True


@pytest.mark.asyncio
async def test_raw_asgi_disconnect_before_body_iteration_still_closes_upstream() -> None:
    close_finished = False
    upstream_block = asyncio.Event()

    class UnstartedAsyncCleanupStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            await upstream_block.wait()
            yield b"data: [DONE]\n\n"

        async def aclose(self) -> None:
            nonlocal close_finished
            await asyncio.sleep(0.02)
            close_finished = True

    app = create_app(
        settings=Settings(_env_file=None),
        auth_provider=MockAuthProvider(),
        upstream_transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=UnstartedAsyncCleanupStream(),
            )
        ),
    )

    body_bytes = json.dumps(
        {
            "model": "gpt-4o-mini",
            "stream": True,
            "messages": [{"role": "user", "content": "disconnect before first chunk"}],
        }
    ).encode("utf-8")

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 50001),
        "server": ("127.0.0.1", 8000),
    }

    body_delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal body_delivered
        if not body_delivered:
            body_delivered = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        # Disconnect immediately before any SSE body frame is sent
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        return

    async with app.router.lifespan_context(app):
        await asyncio.wait_for(app(scope, receive, send), timeout=5.0)

    assert close_finished is True


@pytest.mark.asyncio
async def test_chat_completions_omits_unset_fields_and_preserves_explicit_and_extras() -> None:
    captured_payloads: list[dict[str, Any]] = []

    def strict_upstream(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(payload)
        # Strict OpenAI-compatible upstream rejects injected tools:null / tool_choice:null
        if "tools" in payload and payload["tools"] is None:
            return httpx.Response(400, json={"error": {"message": "tools must not be null"}})
        if "tool_choice" in payload and payload["tool_choice"] is None:
            return httpx.Response(400, json={"error": {"message": "tool_choice must not be null"}})
        if payload.get("stream"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=(
                    b'data: {"id":"s1","object":"chat.completion.chunk","created":1,'
                    b'"model":"upstream-chat-mini","choices":[{"index":0,"delta":{"content":"ok"}}]}\n\n'
                    b"data: [DONE]\n\n"
                ),
            )
        return httpx.Response(
            200,
            json={
                "id": "c-strict",
                "object": "chat.completion",
                "created": 1,
                "model": payload["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    app = create_app(
        settings=Settings(_env_file=None),
        auth_provider=MockAuthProvider(),
        upstream_transport=httpx.MockTransport(strict_upstream),
    )

    async with _client_for_app(app) as client:
        # 1. Omitted tools/tool_choice/stream must NOT be injected; nested nulls & extras preserved
        resp1 = await client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o-mini",
                "messages": [
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "ping", "arguments": "{}"},
                            }
                        ],
                    },
                    {"role": "user", "content": "continue"},
                ],
                "temperature": 0.2,
                "seed": 42,
                "extra_null": None,
            },
        )
        assert resp1.status_code == 200
        sent1 = captured_payloads[-1]
        assert "tools" not in sent1
        assert "tool_choice" not in sent1
        assert "stream" not in sent1
        assert sent1["model"] == "upstream-chat-mini"
        assert sent1["messages"][0]["content"] is None
        assert sent1["temperature"] == 0.2
        assert sent1["seed"] == 42
        assert "extra_null" in sent1 and sent1["extra_null"] is None

        # 2. Explicit stream=False, tools, and tool_choice are preserved verbatim
        resp2 = await client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o",
                "stream": False,
                "messages": [{"role": "user", "content": "call ping"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {"name": "ping", "parameters": {"type": "object"}},
                    }
                ],
                "tool_choice": "auto",
            },
        )
        assert resp2.status_code == 200
        sent2 = captured_payloads[-1]
        assert sent2["model"] == "upstream-chat-pro"
        assert "stream" in sent2 and sent2["stream"] is False
        assert len(sent2["tools"]) == 1
        assert sent2["tool_choice"] == "auto"

        # 3. Streaming request keeps explicit stream=True and omits unset tools/tool_choice
        resp3 = await client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": "stream strict"}],
            },
        )
        assert resp3.status_code == 200
        sent3 = captured_payloads[-1]
        assert sent3["stream"] is True
        assert "tools" not in sent3
        assert "tool_choice" not in sent3


@pytest.mark.asyncio
async def test_downstream_api_key_non_ascii_raw_headers_return_401_and_ascii_works() -> None:
    configured_key = "sk-valid-ascii-999"
    app = create_app(
        settings=Settings(_env_file=None, downstream_api_key=configured_key),
    )

    async def raw_get_models(
        headers: list[tuple[bytes, bytes]],
    ) -> tuple[int, dict[str, str], bytes]:
        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/v1/models",
            "raw_path": b"/v1/models",
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 50002),
            "server": ("127.0.0.1", 8000),
        }
        sent_start: dict[str, Any] = {}
        body_parts: list[bytes] = []
        req_sent = False

        async def receive() -> dict[str, Any]:
            nonlocal req_sent
            if not req_sent:
                req_sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                sent_start.update(message)
            elif message["type"] == "http.response.body":
                body_parts.append(message.get("body", b""))

        await app(scope, receive, send)
        resp_headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in sent_start.get("headers", [])
        }
        return int(sent_start["status"]), resp_headers, b"".join(body_parts)

    async with app.router.lifespan_context(app):
        # 1. Raw non-ASCII bytes in Authorization: Bearer must yield 401 (never 500)
        for bad_headers in (
            [
                (b"authorization", "Bearer secret-密钥-token".encode()),
                (b"x-request-id", b"req-nonascii-utf8"),
            ],
            [
                (b"authorization", b"Bearer \xff\xfe\x80"),
                (b"x-request-id", b"req-nonascii-raw"),
            ],
            [
                (b"x-api-key", "xkey-🔑-secret".encode()),
                (b"x-request-id", b"req-nonascii-xapikey"),
            ],
        ):
            status, resp_headers, raw_body = await raw_get_models(bad_headers)
            assert status == 401
            assert "x-request-id" in resp_headers
            payload = json.loads(raw_body.decode("utf-8"))
            assert payload["error"]["code"] == "invalid_api_key"
            assert payload["error"]["type"] == "authentication_error"
            assert configured_key.encode("ascii") not in raw_body
            assert b"secret-" not in raw_body

        # 2. Wrong ASCII key yields 401
        status_wrong, _, _ = await raw_get_models([(b"authorization", b"Bearer sk-wrong-ascii")])
        assert status_wrong == 401

        # 3. Correct ASCII key via Authorization Bearer and X-Api-Key both succeed
        status_ok_bearer, _, _ = await raw_get_models(
            [(b"authorization", f"Bearer {configured_key}".encode("ascii"))]
        )
        assert status_ok_bearer == 200

        status_ok_xkey, _, _ = await raw_get_models(
            [(b"x-api-key", configured_key.encode("ascii"))]
        )
        assert status_ok_xkey == 200
