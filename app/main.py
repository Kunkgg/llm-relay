from __future__ import annotations

import hmac
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any, TextIO

import anyio
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.adapters.base import ProtocolAdapter, ProtocolAdapterError
from app.adapters.openai_compat import OpenAICompatAdapter
from app.adapters.sse import SSEParseError, SSEParser, format_sse_data, format_sse_done
from app.auth.base import AuthError, AuthProvider
from app.auth.corp_sso import (
    CorpSsoPasswordAuthProvider,
    SsoLoginClient,
    UnimplementedCorpSsoClient,
)
from app.auth.file_token import FileTokenAuthProvider, RefreshCallback
from app.auth.mock import MockAuthProvider
from app.cache.ttl import TTLCache
from app.errors import RelayError, make_error_payload
from app.logging_setup import (
    build_chat_request_summary,
    configure_logging,
    get_request_id,
    reset_request_id,
    set_request_id,
)
from app.settings import AuthProviderType, Settings, UpstreamMode
from app.upstream.client import HeaderHook, UpstreamClient
from app.upstream.mock import MockUpstreamTransport


class ChatCompletionRequest(BaseModel):
    """Structured OpenAI chat completion request preserving optional extra fields."""

    model_config = ConfigDict(extra="allow")

    model: str = Field(..., min_length=1)
    messages: list[dict[str, Any]] = Field(..., min_length=1)
    stream: bool = False
    tools: list[dict[str, Any]] | None = None
    tool_choice: Any = None


class _ManagedStreamingResponse(StreamingResponse):
    """StreamingResponse that guarantees shielded cleanup of pre-acquired stream resources."""

    def __init__(
        self,
        content: AsyncIterator[str],
        *,
        cleanup: Callable[[], Awaitable[None]],
        **kwargs: Any,
    ) -> None:
        super().__init__(content, **kwargs)
        self._cleanup = cleanup

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                aclose = getattr(self.body_iterator, "aclose", None)
                if callable(aclose):
                    await aclose()
                await self._cleanup()


@dataclass
class AppState:
    """Explicit runtime dependencies owned by the FastAPI application."""

    settings: Settings
    logger: logging.Logger
    auth_provider: AuthProvider
    protocol_adapter: ProtocolAdapter
    upstream_client: UpstreamClient
    upstream_transport: httpx.AsyncBaseTransport | None
    models_cache: TTLCache[dict[str, Any]]


def _build_default_auth_provider(
    settings: Settings,
    *,
    file_refresh_callback: RefreshCallback | None = None,
    sso_login_client: SsoLoginClient | None = None,
    epoch_clock: Callable[[], float] | None = None,
) -> AuthProvider:
    clock_fn = epoch_clock or time.time
    if settings.auth_provider is AuthProviderType.MOCK:
        return MockAuthProvider(
            refresh_margin_sec=settings.token_refresh_margin_sec,
            clock=clock_fn,
        )
    if settings.auth_provider is AuthProviderType.FILE:
        return FileTokenAuthProvider(
            token_file_path=settings.token_file_path,
            refresh_margin_sec=settings.token_refresh_margin_sec,
            refresh_callback=file_refresh_callback,
            clock=clock_fn,
        )
    return CorpSsoPasswordAuthProvider(
        username=settings.corp_sso_username,
        password=settings.corp_sso_password,
        login_client=sso_login_client or UnimplementedCorpSsoClient(),
        refresh_margin_sec=settings.token_refresh_margin_sec,
        login_timeout_sec=settings.upstream_timeout_sec,
        clock=clock_fn,
    )


def _check_downstream_api_key(request: Request, settings: Settings) -> None:
    if settings.downstream_api_key is None:
        return
    expected = settings.downstream_api_key.get_secret_value()
    provided: str | None = None
    auth_header = request.headers.get("authorization")
    if auth_header:
        parts = auth_header.split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            provided = parts[1].strip()
    if provided is None:
        api_key_hdr = request.headers.get("x-api-key")
        if api_key_hdr:
            provided = api_key_hdr.strip()

    if not provided:
        raise RelayError(
            "Invalid or missing API key.",
            status_code=401,
            error_type="authentication_error",
            error_code="invalid_api_key",
        )
    try:
        provided_bytes = provided.encode("ascii")
        expected_bytes = expected.encode("ascii")
    except UnicodeEncodeError:
        raise RelayError(
            "Invalid or missing API key.",
            status_code=401,
            error_type="authentication_error",
            error_code="invalid_api_key",
        ) from None

    if not hmac.compare_digest(provided_bytes, expected_bytes):
        raise RelayError(
            "Invalid or missing API key.",
            status_code=401,
            error_type="authentication_error",
            error_code="invalid_api_key",
        )


def _safe_json_error(
    *,
    status_code: int,
    message: str,
    error_type: str,
    code: str,
    request_id: str,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=make_error_payload(
            message=message,
            error_type=error_type,
            code=code,
            request_id=request_id,
        ),
        headers={"X-Request-Id": request_id},
    )


def create_app(
    settings: Settings | None = None,
    *,
    auth_provider: AuthProvider | None = None,
    protocol_adapter: ProtocolAdapter | None = None,
    upstream_transport: httpx.AsyncBaseTransport | None = None,
    upstream_client: UpstreamClient | None = None,
    header_hook: HeaderHook | None = None,
    file_refresh_callback: RefreshCallback | None = None,
    sso_login_client: SsoLoginClient | None = None,
    monotonic_clock: Callable[[], float] | None = None,
    epoch_clock: Callable[[], float] | None = None,
    log_stream: TextIO | None = None,
) -> FastAPI:
    """Create the FastAPI application with injectable auth, adapter, and upstream boundaries."""
    cfg = settings or Settings()
    logger = configure_logging(cfg, stream=log_stream)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        resolved_auth = auth_provider or _build_default_auth_provider(
            cfg,
            file_refresh_callback=file_refresh_callback,
            sso_login_client=sso_login_client,
            epoch_clock=epoch_clock,
        )
        resolved_adapter = protocol_adapter or OpenAICompatAdapter(model_map=cfg.model_map)

        resolved_transport = upstream_transport
        if (
            resolved_transport is None
            and upstream_client is None
            and cfg.upstream_mode is UpstreamMode.MOCK
        ):
            upstream_model_ids = list(dict.fromkeys(cfg.model_map.values()))
            resolved_transport = MockUpstreamTransport(
                upstream_models=upstream_model_ids or None,
                require_auth=True,
            )

        resolved_client = upstream_client or UpstreamClient(
            base_url=cfg.upstream_base_url,
            auth_provider=resolved_auth,
            timeout_sec=cfg.upstream_timeout_sec,
            transport=resolved_transport,
            header_hook=header_hook,
        )
        models_cache: TTLCache[dict[str, Any]] = TTLCache(
            max_size=cfg.models_cache_max_size,
            default_ttl_sec=cfg.models_cache_ttl_sec,
            clock=monotonic_clock or time.monotonic,
        )
        app.state.relay = AppState(
            settings=cfg,
            logger=logger,
            auth_provider=resolved_auth,
            protocol_adapter=resolved_adapter,
            upstream_client=resolved_client,
            upstream_transport=resolved_transport,
            models_cache=models_cache,
        )
        logger.info("llm-relay startup", extra={"event_data": cfg.safe_summary()})
        try:
            yield
        finally:
            await resolved_client.aclose()
            await resolved_auth.aclose()
            logger.info("llm-relay shutdown complete")

    app = FastAPI(
        title="llm-relay",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def request_context_middleware(request: Request, call_next):
        token = set_request_id(request.headers.get("x-request-id"))
        req_id = get_request_id()
        start = time.monotonic()
        try:
            response = await call_next(request)
            response.headers["X-Request-Id"] = req_id
            elapsed_ms = round((time.monotonic() - start) * 1000.0, 2)
            logger.info(
                "http_request_completed",
                extra={
                    "event_data": {
                        "method": request.method,
                        "path": request.url.path,
                        "status_code": response.status_code,
                        "latency_ms": elapsed_ms,
                    }
                },
            )
            return response
        except Exception:
            elapsed_ms = round((time.monotonic() - start) * 1000.0, 2)
            logger.error(
                "http_request_unhandled_error",
                extra={
                    "event_data": {
                        "method": request.method,
                        "path": request.url.path,
                        "latency_ms": elapsed_ms,
                    }
                },
            )
            return _safe_json_error(
                status_code=500,
                message="Internal relay error.",
                error_type="server_error",
                code="internal_error",
                request_id=req_id,
            )
        finally:
            reset_request_id(token)

    @app.exception_handler(RelayError)
    async def handle_relay_error(request: Request, exc: RelayError) -> JSONResponse:
        return _safe_json_error(
            status_code=exc.status_code,
            message=exc.safe_message,
            error_type=exc.error_type,
            code=exc.error_code,
            request_id=get_request_id(),
        )

    @app.exception_handler(AuthError)
    async def handle_auth_error(request: Request, exc: AuthError) -> JSONResponse:
        return _safe_json_error(
            status_code=exc.status_code,
            message=exc.safe_message,
            error_type="authentication_error",
            code=exc.error_code,
            request_id=get_request_id(),
        )

    @app.exception_handler(ProtocolAdapterError)
    async def handle_adapter_error(request: Request, exc: ProtocolAdapterError) -> JSONResponse:
        status = 400 if exc.code == "invalid_request" else 502
        return _safe_json_error(
            status_code=status,
            message=exc.safe_message,
            error_type="invalid_request_error" if status == 400 else "upstream_error",
            code=exc.code,
            request_id=get_request_id(),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return _safe_json_error(
            status_code=422,
            message="Request payload validation failed.",
            error_type="invalid_request_error",
            code="invalid_request_body",
            request_id=get_request_id(),
        )

    @app.exception_handler(HTTPException)
    async def handle_http_exception(request: Request, exc: HTTPException) -> JSONResponse:
        return _safe_json_error(
            status_code=exc.status_code,
            message="Request could not be processed.",
            error_type="invalid_request_error" if exc.status_code < 500 else "server_error",
            code=f"http_{exc.status_code}",
            request_id=get_request_id(),
        )

    @app.get("/health")
    async def health(request: Request) -> dict[str, Any]:
        state: AppState = request.app.state.relay
        return {
            "status": "ok",
            "mode": {
                "upstream": state.settings.upstream_mode.value,
                "auth": state.settings.auth_provider.value,
            },
        }

    @app.get("/v1/models")
    async def list_models(request: Request) -> dict[str, Any]:
        state: AppState = request.app.state.relay
        _check_downstream_api_key(request, state.settings)
        req_id = get_request_id()

        async def _load_models() -> dict[str, Any]:
            upstream_req = state.protocol_adapter.build_models_request()
            raw = await state.upstream_client.send_json(upstream_req, request_id=req_id)
            return state.protocol_adapter.parse_models_response(raw)

        return await state.models_cache.get_or_set("models", _load_models)

    @app.post("/v1/chat/completions")
    async def chat_completions(
        body: ChatCompletionRequest,
        request: Request,
    ):
        state: AppState = request.app.state.relay
        _check_downstream_api_key(request, state.settings)
        req_id = get_request_id()
        payload = body.model_dump(exclude_unset=True)

        state.logger.info(
            "chat_completion_request",
            extra={
                "event_data": build_chat_request_summary(
                    payload,
                    include_payloads=state.settings.log_payloads,
                    max_value_len=state.settings.log_max_value_len,
                )
            },
        )

        upstream_req = state.protocol_adapter.build_chat_request(payload)

        if not body.stream:
            raw_resp = await state.upstream_client.send_json(upstream_req, request_id=req_id)
            return state.protocol_adapter.parse_chat_response(raw_resp, requested_model=body.model)

        # Streaming: establish upstream response & perform any pre-stream 401 retry
        # BEFORE sending HTTP 200 text/event-stream headers downstream.
        exit_stack = AsyncExitStack()
        try:
            upstream_stream = await exit_stack.enter_async_context(
                state.upstream_client.open_stream(upstream_req, request_id=req_id)
            )
        except BaseException:
            with anyio.CancelScope(shield=True):
                await exit_stack.aclose()
            raise

        async def _close_stream_resources() -> None:
            with anyio.CancelScope(shield=True):
                await exit_stack.aclose()

        async def _sse_generator() -> AsyncIterator[str]:
            parser = SSEParser()
            done_sent = False
            try:
                async for raw_chunk in upstream_stream.iter_bytes():
                    for event in parser.feed(raw_chunk):
                        parsed = state.protocol_adapter.parse_chat_stream_event(
                            event, requested_model=body.model
                        )
                        if parsed.is_done:
                            if not done_sent:
                                done_sent = True
                                yield format_sse_done()
                            return
                        if parsed.chunk is not None:
                            yield format_sse_data(parsed.chunk)

                for trailing in parser.finish():
                    parsed = state.protocol_adapter.parse_chat_stream_event(
                        trailing, requested_model=body.model
                    )
                    if parsed.is_done:
                        if not done_sent:
                            done_sent = True
                            yield format_sse_done()
                        return
                    if parsed.chunk is not None:
                        yield format_sse_data(parsed.chunk)

                if not done_sent:
                    done_sent = True
                    yield format_sse_done()
            except (SSEParseError, ProtocolAdapterError) as exc:
                safe_msg = (
                    exc.safe_message
                    if isinstance(exc, ProtocolAdapterError)
                    else "Upstream SSE stream could not be decoded."
                )
                code = exc.code if isinstance(exc, ProtocolAdapterError) else "malformed_sse_stream"
                state.logger.warning(
                    "chat_stream_protocol_error",
                    extra={"event_data": {"code": code, "request_id": req_id}},
                )
                yield format_sse_data(
                    make_error_payload(
                        message=safe_msg,
                        error_type="upstream_error",
                        code=code,
                        request_id=req_id,
                    )
                )
                if not done_sent:
                    done_sent = True
                    yield format_sse_done()
            except RelayError as exc:
                state.logger.warning(
                    "chat_stream_upstream_error",
                    extra={"event_data": {"code": exc.error_code, "request_id": req_id}},
                )
                yield format_sse_data(
                    make_error_payload(
                        message=exc.safe_message,
                        error_type=exc.error_type,
                        code=exc.error_code,
                        request_id=req_id,
                    )
                )
                if not done_sent:
                    done_sent = True
                    yield format_sse_done()
            except Exception:
                state.logger.error(
                    "chat_stream_unexpected_error",
                    extra={"event_data": {"request_id": req_id}},
                )
                yield format_sse_data(
                    make_error_payload(
                        message="Upstream stream terminated unexpectedly.",
                        error_type="server_error",
                        code="stream_internal_error",
                        request_id=req_id,
                    )
                )
                if not done_sent:
                    done_sent = True
                    yield format_sse_done()
            finally:
                await _close_stream_resources()

        return _ManagedStreamingResponse(
            _sse_generator(),
            cleanup=_close_stream_resources,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Request-Id": req_id,
            },
        )

    return app
