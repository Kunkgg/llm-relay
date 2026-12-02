from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import anyio
import httpx
import pytest

from app.adapters.base import UpstreamRequest
from app.auth.mock import MockAuthProvider
from app.errors import (
    UpstreamAuthError,
    UpstreamBadResponseError,
    UpstreamConnectionError,
    UpstreamStatusError,
    UpstreamTimeoutError,
)
from app.upstream.client import UpstreamClient, UpstreamStream


class TrackingByteStream(httpx.AsyncByteStream):
    """Async stream that tracks incremental reads and explicit aclose()."""

    def __init__(self, chunks: list[bytes], *, fail_after_index: int | None = None) -> None:
        self._chunks = chunks
        self._fail_after_index = fail_after_index
        self.yielded = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for idx, chunk in enumerate(self._chunks):
            self.yielded += 1
            yield chunk
            if self._fail_after_index is not None and idx == self._fail_after_index:
                raise httpx.ReadError("simulated mid-stream network reset")

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_upstream_client_injects_auth_and_blocks_header_overwrite() -> None:
    captured_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(dict(request.headers))
        return httpx.Response(200, json={"ok": True})

    auth = MockAuthProvider(token_prefix="real-auth")
    client = UpstreamClient(
        base_url="http://mock.upstream.local",
        auth_provider=auth,
        transport=httpx.MockTransport(handler),
        header_hook=lambda req, req_id: {
            "X-Relay-Hook": "active",
            "Authorization": "Bearer hook-tried-to-overwrite",
        },
    )

    req = UpstreamRequest(
        method="GET",
        path="/v1/models",
        headers={"Authorization": "Bearer downstream-spoofed-token"},
    )
    data = await client.send_json(req, request_id="req-hdr-1")
    assert data == {"ok": True}
    assert captured_headers["authorization"] == "Bearer real-auth-v1"
    assert captured_headers["x-relay-hook"] == "active"
    assert captured_headers["x-request-id"] == "req-hdr-1"

    await client.aclose()
    await auth.aclose()


@pytest.mark.asyncio
async def test_upstream_client_401_retries_once_then_exhausts_safely() -> None:
    attempts = 0

    def succeed_on_v2(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if request.headers.get("authorization") == "Bearer retry-v1":
            return httpx.Response(401, text="RAW_SECRET_401_BODY_DO_NOT_LEAK")
        return httpx.Response(200, json={"status": "recovered"})

    auth = MockAuthProvider(token_prefix="retry")
    client = UpstreamClient(
        base_url="http://mock.upstream.local",
        auth_provider=auth,
        transport=httpx.MockTransport(succeed_on_v2),
    )

    result = await client.send_json(UpstreamRequest("GET", "/v1/models"), request_id="req-401-ok")
    assert result == {"status": "recovered"}
    assert attempts == 2
    assert auth.refresh_count == 2
    await client.aclose()
    await auth.aclose()

    # Now test exhaustion: always returns 401 -> retries at most once (2 total attempts)
    always_401_attempts = 0

    def always_401(request: httpx.Request) -> httpx.Response:
        nonlocal always_401_attempts
        always_401_attempts += 1
        return httpx.Response(401, text="SENSITIVE_UPSTREAM_INTERNAL_401_DETAIL")

    auth2 = MockAuthProvider(token_prefix="exhaust")
    client2 = UpstreamClient(
        base_url="http://mock.upstream.local",
        auth_provider=auth2,
        transport=httpx.MockTransport(always_401),
    )
    with pytest.raises(UpstreamAuthError) as exc_info:
        await client2.send_json(UpstreamRequest("GET", "/v1/models"), request_id="req-401-fail")
    assert always_401_attempts == 2
    assert auth2.refresh_count == 2
    assert "SENSITIVE_UPSTREAM_INTERNAL_401_DETAIL" not in exc_info.value.safe_message
    await client2.aclose()
    await auth2.aclose()


@pytest.mark.asyncio
async def test_upstream_client_concurrent_401_triggers_single_refresh() -> None:
    def reject_v1(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") == "Bearer conc-v1":
            return httpx.Response(401, text="stale token")
        return httpx.Response(200, json={"token_ok": True})

    auth = MockAuthProvider(token_prefix="conc", refresh_delay_sec=0.02)
    client = UpstreamClient(
        base_url="http://mock.upstream.local",
        auth_provider=auth,
        transport=httpx.MockTransport(reject_v1),
    )

    # Warm v1 credential so all 10 requests start with v1 and hit 401 concurrently
    await auth.get_credential()
    assert auth.refresh_count == 1

    results = await asyncio.gather(
        *(
            client.send_json(UpstreamRequest("GET", "/v1/models"), request_id=f"req-c-{i}")
            for i in range(10)
        )
    )
    assert all(r == {"token_ok": True} for r in results)
    # 1 initial + 1 single-flight refresh across all 10 concurrent 401s
    assert auth.refresh_count == 2
    await client.aclose()
    await auth.aclose()


@pytest.mark.asyncio
async def test_upstream_client_stream_401_retry_and_lifetime_close() -> None:
    stream_body = TrackingByteStream([b'data: {"ok":1}\n\n', b"data: [DONE]\n\n"])
    first_401_stream = TrackingByteStream([b"unauthorized body"])
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.headers.get("authorization") == "Bearer strm-v1":
            return httpx.Response(401, stream=first_401_stream)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=stream_body,
        )

    auth = MockAuthProvider(token_prefix="strm")
    client = UpstreamClient(
        base_url="http://mock.upstream.local",
        auth_provider=auth,
        transport=httpx.MockTransport(handler),
    )

    chunks: list[bytes] = []
    async with client.open_stream(
        UpstreamRequest("POST", "/v1/chat/completions", json_body={"stream": True}),
        request_id="req-stream-1",
    ) as stream:
        async for chunk in stream.iter_bytes():
            chunks.append(chunk)
            # Break early to simulate client disconnect / early close
            break

    assert calls == 2
    assert first_401_stream.closed is True
    assert stream_body.yielded == 1  # Streaming did not eagerly buffer entire body
    assert stream_body.closed is True  # Upstream stream explicitly closed on early exit
    assert chunks == [b'data: {"ok":1}\n\n']
    await client.aclose()
    await auth.aclose()


@pytest.mark.asyncio
async def test_upstream_client_handles_timeout_connect_status_and_malformed_json_safely() -> None:
    auth = MockAuthProvider()

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out reading internal-secret-host")

    c_timeout = UpstreamClient(
        base_url="http://mock.upstream.local",
        auth_provider=auth,
        transport=httpx.MockTransport(timeout_handler),
    )
    with pytest.raises(UpstreamTimeoutError) as exc_t:
        await c_timeout.send_json(UpstreamRequest("GET", "/v1/models"), request_id="r1")
    assert "internal-secret-host" not in exc_t.value.safe_message
    await c_timeout.aclose()

    def connect_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused to 10.99.88.77")

    c_connect = UpstreamClient(
        base_url="http://mock.upstream.local",
        auth_provider=auth,
        transport=httpx.MockTransport(connect_handler),
    )
    with pytest.raises(UpstreamConnectionError) as exc_c:
        await c_connect.send_json(UpstreamRequest("GET", "/v1/models"), request_id="r2")
    assert "10.99.88.77" not in exc_c.value.safe_message
    await c_connect.aclose()

    def status_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="SENSITIVE_BACKEND_STACKTRACE_XYZ")

    c_status = UpstreamClient(
        base_url="http://mock.upstream.local",
        auth_provider=auth,
        transport=httpx.MockTransport(status_handler),
    )
    with pytest.raises(UpstreamStatusError) as exc_s:
        await c_status.send_json(UpstreamRequest("GET", "/v1/models"), request_id="r3")
    assert "SENSITIVE_BACKEND_STACKTRACE_XYZ" not in exc_s.value.safe_message
    await c_status.aclose()

    def bad_json_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json SECRET_HTML</html>")

    c_json = UpstreamClient(
        base_url="http://mock.upstream.local",
        auth_provider=auth,
        transport=httpx.MockTransport(bad_json_handler),
    )
    with pytest.raises(UpstreamBadResponseError) as exc_j:
        await c_json.send_json(UpstreamRequest("GET", "/v1/models"), request_id="r4")
    assert "SECRET_HTML" not in exc_j.value.safe_message
    await c_json.aclose()
    await auth.aclose()


@pytest.mark.asyncio
async def test_upstream_stream_aclose_shielded_under_cancel_and_retryable_on_failure() -> None:
    # 1. Cancelled via anyio CancelScope (ASGI StreamingResponse disconnect pattern)
    anyio_close_started = False
    anyio_close_finished = False
    anyio_first_chunk = asyncio.Event()
    anyio_block = asyncio.Event()

    class BlockingAsyncCloseStream(httpx.AsyncByteStream):
        def __init__(self, first_ev: asyncio.Event, block_ev: asyncio.Event) -> None:
            self._first_ev = first_ev
            self._block_ev = block_ev
            self.started = False
            self.finished = False
            self.calls = 0

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'data: {"ok":1}\n\n'
            self._first_ev.set()
            await self._block_ev.wait()

        async def aclose(self) -> None:
            self.calls += 1
            self.started = True
            await asyncio.sleep(0.02)
            self.finished = True

    anyio_stream = BlockingAsyncCloseStream(anyio_first_chunk, anyio_block)
    auth = MockAuthProvider(token_prefix="cancel-anyio")
    client = UpstreamClient(
        base_url="http://mock.upstream.local",
        auth_provider=auth,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=anyio_stream,
            )
        ),
    )

    async def consume_in_tg() -> None:
        async with client.open_stream(
            UpstreamRequest("POST", "/v1/chat/completions", json_body={"stream": True}),
            request_id="req-cancel-anyio",
        ) as stream:
            async for _chunk in stream.iter_bytes():
                pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(consume_in_tg)
        await anyio_first_chunk.wait()
        tg.cancel_scope.cancel()

    anyio_close_started = anyio_stream.started
    anyio_close_finished = anyio_stream.finished
    assert anyio_close_started is True
    assert anyio_close_finished is True
    assert anyio_stream.calls == 1

    # 2. Direct asyncio.Task.cancel() still finishes async aclose()
    direct_first = asyncio.Event()
    direct_block = asyncio.Event()
    direct_stream = BlockingAsyncCloseStream(direct_first, direct_block)
    client_direct = UpstreamClient(
        base_url="http://mock.upstream.local",
        auth_provider=auth,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=direct_stream,
            )
        ),
    )

    async def consume_direct() -> None:
        async with client_direct.open_stream(
            UpstreamRequest("POST", "/v1/chat/completions", json_body={"stream": True}),
            request_id="req-cancel-direct",
        ) as stream:
            async for _chunk in stream.iter_bytes():
                pass

    task = asyncio.create_task(consume_direct())
    await direct_first.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert direct_stream.started is True
    assert direct_stream.finished is True
    assert direct_stream.calls == 1

    # 3. UpstreamStream._closed is only marked after aclose() completes, allowing retry
    class FailOnceCloseResponse:
        status_code = 200

        def __init__(self) -> None:
            self.calls = 0
            self.completed = False

        async def aclose(self) -> None:
            self.calls += 1
            await asyncio.sleep(0)
            if self.calls == 1:
                raise RuntimeError("transient close failure")
            self.completed = True

    flaky_response = FailOnceCloseResponse()
    wrapped = UpstreamStream(flaky_response)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="transient close failure"):
        await wrapped.aclose()
    assert flaky_response.calls == 1
    assert flaky_response.completed is False

    # Retry succeeds and subsequent call is an idempotent no-op
    await wrapped.aclose()
    assert flaky_response.calls == 2
    assert flaky_response.completed is True
    await wrapped.aclose()
    assert flaky_response.calls == 2

    await client.aclose()
    await client_direct.aclose()
    await auth.aclose()
