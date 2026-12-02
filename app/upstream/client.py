from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import anyio
import httpx

from app.adapters.base import UpstreamRequest
from app.auth.base import AuthCredential, AuthProvider
from app.errors import (
    UpstreamAuthError,
    UpstreamBadResponseError,
    UpstreamConnectionError,
    UpstreamStatusError,
    UpstreamTimeoutError,
)

HeaderHook = Callable[[UpstreamRequest, str], dict[str, str]]


class UpstreamStream:
    """Explicit lifetime wrapper around a streaming upstream httpx.Response."""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response
        self._closed = False

    @property
    def status_code(self) -> int:
        return self._response.status_code

    async def iter_bytes(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._response.aiter_bytes():
                yield chunk
        except httpx.TimeoutException as exc:
            raise UpstreamTimeoutError("Upstream stream timed out mid-response.") from exc
        except httpx.HTTPError as exc:
            raise UpstreamConnectionError("Upstream stream failed mid-response.") from exc

    async def aclose(self) -> None:
        if not self._closed:
            with anyio.CancelScope(shield=True):
                await self._response.aclose()
            self._closed = True


class UpstreamClient:
    """Async HTTP client wrapping connection pool, credential injection, and 401 single-retry.

    Security & reliability invariants:
    - Auth headers from `AuthProvider` are applied LAST and cannot be overwritten by
      downstream/request headers or custom header hooks.
    - On HTTP 401, forces a generation-aware credential refresh and retries AT MOST ONCE.
    - For streaming, establishes the upstream response and status code BEFORE yielding,
      so pre-stream 401 retries and pre-stream errors happen before HTTP 200 is sent
      downstream. Never retries after streaming has started.
    - Raw upstream error bodies and low-level exception messages are NEVER exposed in
      raised `UpstreamError.safe_message`.
    """

    def __init__(
        self,
        *,
        base_url: str,
        auth_provider: AuthProvider,
        timeout_sec: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
        header_hook: HeaderHook | None = None,
        max_connections: int = 100,
        max_keepalive_connections: int = 20,
    ) -> None:
        self._auth_provider = auth_provider
        self._header_hook = header_hook
        timeout = httpx.Timeout(timeout_sec, connect=min(10.0, timeout_sec))
        limits = httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
        )
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            limits=limits,
            transport=transport,
        )

    def build_headers(
        self,
        request: UpstreamRequest,
        *,
        credential: AuthCredential,
        request_id: str,
        accept_sse: bool = False,
    ) -> dict[str, str]:
        """Compose upstream headers with strict auth header precedence."""
        merged: dict[str, str] = {}

        def _set_ci(target: dict[str, str], key: str, value: str) -> None:
            lower = key.lower()
            for existing in list(target.keys()):
                if existing.lower() == lower:
                    del target[existing]
            target[key] = value

        # 1. Request-level headers (lowest precedence)
        for k, v in request.headers.items():
            _set_ci(merged, k, v)

        # 2. Extension hook headers (for company-specific headers outside auth)
        if self._header_hook is not None:
            for k, v in self._header_hook(request, request_id).items():
                _set_ci(merged, k, v)

        # 3. Standard relay tracing & Accept headers
        _set_ci(merged, "X-Request-Id", request_id)
        if accept_sse:
            _set_ci(merged, "Accept", "text/event-stream")
        elif not any(k.lower() == "accept" for k in merged):
            _set_ci(merged, "Accept", "application/json")

        # 4. Auth credentials ALWAYS win and cannot be overwritten
        for k, v in credential.auth_headers().items():
            _set_ci(merged, k, v)

        return merged

    def _build_httpx_request(
        self,
        request: UpstreamRequest,
        *,
        credential: AuthCredential,
        request_id: str,
        accept_sse: bool = False,
    ) -> httpx.Request:
        headers = self.build_headers(
            request,
            credential=credential,
            request_id=request_id,
            accept_sse=accept_sse,
        )
        return self._client.build_request(
            method=request.method,
            url=request.path,
            params=request.params or None,
            headers=headers,
            json=request.json_body,
        )

    async def _send_with_auth_retry(
        self,
        request: UpstreamRequest,
        *,
        request_id: str,
        stream: bool,
    ) -> httpx.Response:
        credential = await self._auth_provider.get_credential()

        for attempt in range(2):
            httpx_req = self._build_httpx_request(
                request,
                credential=credential,
                request_id=request_id,
                accept_sse=stream,
            )
            try:
                response = await self._client.send(httpx_req, stream=stream)
            except httpx.TimeoutException as exc:
                raise UpstreamTimeoutError("Upstream request timed out.") from exc
            except httpx.HTTPError as exc:
                raise UpstreamConnectionError("Failed to connect to upstream service.") from exc

            if response.status_code == 401:
                with anyio.CancelScope(shield=True):
                    await response.aclose()
                if attempt == 0:
                    credential = await self._auth_provider.get_credential(
                        force_refresh=True,
                        rejected_version=credential.version,
                        rejected_credential=credential,
                    )
                    continue
                raise UpstreamAuthError("Upstream rejected authentication credentials after retry.")

            if response.status_code >= 400:
                status_code = response.status_code
                with anyio.CancelScope(shield=True):
                    await response.aclose()
                raise UpstreamStatusError(
                    f"Upstream service returned HTTP {status_code}.",
                    upstream_status=status_code,
                )

            return response

        raise UpstreamAuthError("Upstream rejected authentication credentials.")

    async def send_json(self, request: UpstreamRequest, *, request_id: str) -> dict[str, Any]:
        """Send a non-streaming JSON request with single 401 retry."""
        response = await self._send_with_auth_retry(request, request_id=request_id, stream=False)
        try:
            data = response.json()
        except ValueError as exc:
            raise UpstreamBadResponseError(
                "Upstream returned a non-JSON response payload."
            ) from exc
        finally:
            with anyio.CancelScope(shield=True):
                await response.aclose()

        if not isinstance(data, dict):
            raise UpstreamBadResponseError("Upstream JSON response must be an object.")
        return data

    @asynccontextmanager
    async def open_stream(
        self,
        request: UpstreamRequest,
        *,
        request_id: str,
    ) -> AsyncIterator[UpstreamStream]:
        """Establish an upstream stream before yielding, guaranteeing close on exit."""
        response = await self._send_with_auth_retry(request, request_id=request_id, stream=True)
        stream = UpstreamStream(response)
        try:
            yield stream
        finally:
            with anyio.CancelScope(shield=True):
                await stream.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()
