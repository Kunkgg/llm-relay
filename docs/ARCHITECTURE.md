# 架构设计（ARCHITECTURE）

> 本文档描述 `llm-relay` 的模块化设计、可注入契约与运行时可靠性边界。本仓库仅包含合成/模拟（mock/synthetic）实现，企业私有协议细节不在本仓库范围内。

## 1. 模块布局

- `app/settings.py`：`Settings`（基于 `pydantic-settings`），负责环境变量解析、严格枚举/URL/JSON 映射/数值边界校验、敏感字段保护（`SecretStr` + `safe_summary()`）。
- `app/logging_setup.py`：`request_id` 的 `ContextVar` 管理、请求 ID 清洗与长度限制、递归敏感键脱敏（大小写与分隔符变体）、`Bearer`/`Basic` 字符串擦除、长文本截断、JSON/文本格式化与可选轮转文件日志。
- `app/errors.py`：面向客户端的安全异常层级（`RelayError`、`UpstreamError` 等）与 OpenAI 风格错误体构造器 `make_error_payload`。
- `app/cache/ttl.py`：异步安全、有界 LRU `TTLCache`，支持可注入单调时钟（`time.monotonic`）与按 key 单飞加载 `get_or_set`。
- `app/auth/`：
  - `base.py`：`AuthCredential`（屏蔽密钥 `repr`/`str`、显式 UTC POSIX 秒级 `expires_at`）、`AuthProvider` 抽象契约、`SingleFlightAuthProvider`（基于版本号的并发单飞基类）。
  - `mock.py`：`MockAuthProvider`（离线确定性模拟凭据与刷新）。
  - `file_token.py`：`FileTokenAuthProvider`（读取本地 JSON Token 文件；支持外部文件更新重读与显式注入的 `refresh_callback` 边界；不虚构真实刷新协议）。
  - `corp_sso.py`：`SsoLoginClient` 可替换接口、`UnimplementedCorpSsoClient`（真实模式默认 fail-closed）、`MockSsoLoginClient`（离线测试/演示）、`CorpSsoPasswordAuthProvider`。
- `app/adapters/`：
  - `base.py`：`ProtocolAdapter` 抽象契约、`UpstreamRequest`、`StreamParseResult`、`ProtocolAdapterError`。
  - `sse.py`：增量字节级 W3C `SSEParser` 与格式化辅助函数。
  - `openai_compat.py`：`OpenAICompatAdapter`，负责双向模型映射、`/v1/models` 别名重写、`/v1/chat/completions` 请求/响应与 SSE 事件转换。
- `app/upstream/`：
  - `client.py`：`UpstreamClient`（封装 `httpx.AsyncClient` 连接池与超时、请求头组合与认证头最高优先级、401 仅重试一次、流式连接 `asynccontextmanager` 显式生命周期）。
  - `mock.py`：`MockUpstreamTransport`（继承 `httpx.AsyncBaseTransport`，确保默认 mock 模式完整走过与真实 `http` 模式相同的 `UpstreamClient`、`AuthProvider`、`ProtocolAdapter` 和 FastAPI 路由）。
- `app/main.py`：`AppState` 数据类、`create_app(...)` 依赖注入工厂、`lifespan` 资源管理、请求 ID 中间件、安全异常处理与路由实现。
- `app/__main__.py`：`python -m app` 入口，按 `HOST` / `PORT` 启动 `uvicorn`。

## 2. 核心可注入契约

三个核心职责彼此隔离，均可经由 `create_app(...)` 参数独立替换：

1. **`AuthProvider`**（`app/auth/base.py`）
   - `get_credential(force_refresh=False, rejected_version=None, rejected_credential=None) -> AuthCredential`
   - `aclose() -> None`
2. **`ProtocolAdapter`**（`app/adapters/base.py`）
   - `map_downstream_to_upstream_model(model) -> str`
   - `map_upstream_to_downstream_model(model) -> str`
   - `build_models_request() -> UpstreamRequest` / `parse_models_response(payload) -> dict`
   - `build_chat_request(payload) -> UpstreamRequest` / `parse_chat_response(payload, requested_model=...) -> dict`
   - `parse_chat_stream_event(event, requested_model=...) -> StreamParseResult`
3. **`UpstreamClient`**（`app/upstream/client.py`）
   - `send_json(request, request_id=...) -> dict`
   - `open_stream(request, request_id=...) -> AsyncIterator[UpstreamStream]`（`@asynccontextmanager`）
   - `build_headers(...)` + 可选 `header_hook: HeaderHook`

## 3. 并发与单飞（Single-Flight）设计

### 3.1 凭据刷新单飞与延迟 401 防护

`SingleFlightAuthProvider` 使用 `asyncio.Lock` 与单调递增的 `_version` 代际编号解决三类并发竞态：

- **并发过期**：10 个协程同时发现凭据缺失或进入 `TOKEN_REFRESH_MARGIN_SEC` 提前刷新窗口，只有首个拿到锁的协程调用 `_refresh_credential()` 并将 `_version` 递增，其余 9 个在锁内二次检查直接复用新凭据。
- **并发强制刷新（并发 401）**：多个上游请求使用同一旧凭据（如 `version=1`）同时收到 401 并携带 `force_refresh=True, rejected_version=1`（或锁前记录 `observed_version`）；首个协程刷新至 `version=2` 后，其余协程进入锁内看到 `_version > rejected_version`（或 `_version > observed_version`），直接返回 `version=2`，避免重复刷新。
- **延迟到达的旧凭据 401**：请求 A 使用 `version=1` 发出的慢请求在凭据已被请求 B 刷新至 `version=2` 后才收到 401；由于传入 `rejected_version=1 < _version(2)`，直接返回当前有效的 `version=2` 而不破坏新凭据。

### 3.2 `/v1/models` 缓存单飞

`TTLCache.get_or_set("models", loader)` 在缓存未命中时使用按 key 粒度的引用计数 `asyncio.Lock`（`_KeyLockState`），避免并发查询 `/v1/models` 穿透上游且不长时间占用缓存主锁；当该 key 的所有在途等待者结束（正常返回、异常或取消）后自动回收对应锁条目，避免按不同 key 无限增长。

## 4. 流式（SSE）生命周期与失败语义

- **预流式建立连接**：`POST /v1/chat/completions` 在 `stream=true` 时，先通过 `AsyncExitStack` 进入 `upstream_client.open_stream(...)`。上游握手、状态码检查以及预流式 401 重试全部在返回 `_ManagedStreamingResponse`（HTTP `200 text/event-stream`）**之前**完成。
- **预流式失败**：若两次 401 耗尽、超时、连接失败或返回非 2xx，直接返回标准 HTTP 4xx/5xx OpenAI 风格 JSON 错误，不会错误地返回 HTTP `200`。
- **流式传输中资源归属与取消屏蔽**：连接建立成功后，`_ManagedStreamingResponse` 与 SSE 异步生成器共同托管 `AsyncExitStack`，并在清理路径（`UpstreamStream.aclose()`、`UpstreamClient.open_stream()`、`_ManagedStreamingResponse.__call__` 与 `_sse_generator` 的 `finally`）使用 `anyio.CancelScope(shield=True)` 屏蔽取消信号，确保 ASGI `http.disconnect` 或直接任务取消时包含异步 `await` 检查点的关闭流程能执行完毕；即便客户端在生成器尚未开始迭代前断开，也能保证上游连接关闭。`UpstreamStream._closed` 仅在底层 `aclose()` 完成后置位，避免清理未完成时阻断重试。
- **流中失败不重试**：一旦开始向下游输出流式分片，绝不再重试；若中途遇到非法 UTF-8、畸形 JSON、上游错误事件或读流异常，向下游输出一条脱敏后的 OpenAI 风格 SSE error 数据帧，随后输出一次 `data: [DONE]` 并终止流。
- **严格单次 `[DONE]`**：无论上游正常发送 `[DONE]`、重复发送 `[DONE]`、静默 EOF 或流中报错，下游均只收到恰好一次 `data: [DONE]`。
- **增量工具参数无重复拼接**：`OpenAICompatAdapter` 保持每个 `choice.index` 与 `tool_calls[i].index` 的增量 `delta` 原样透传，不重复发送已累积的 `arguments`。

## 5. 日志与安全边界

- **请求体未传字段省略（Null Omission）**：`POST /v1/chat/completions` 使用 Pydantic `body.model_dump(exclude_unset=True)` 构造发往上游的载荷，不会为调用方未提供的可选字段注入 `tools: null`、`tool_choice: null` 或默认 `stream: false`，避免严格 OpenAI 兼容上游拒收；同时完整保留显式传入的字段（含 `stream`）、消息内嵌套的 `null`（如 `assistant` 工具调用消息中的 `content: null`）以及全部额外扩展字段。
- **下游 API Key 传输字符集**：`DOWNSTREAM_API_KEY` 配置校验要求非空可见 ASCII 字符（`0x21-0x7E`，无空白或控制字符），且 `Settings` 启用 `hide_input_in_errors=True` 防止配置校验异常回显密钥；请求校验将提供值与期望值按 ASCII 字节执行 `hmac.compare_digest`，含非 ASCII 字节的 `Authorization` / `X-Api-Key` 请求头直接安全返回 HTTP `401`（`invalid_api_key`），不会抛出 `TypeError` 导致 `500`。

- **上下文隔离**：中间件为每个请求清洗或生成 `X-Request-Id`（剥离换行与非法字符、最长 64 字符），通过 `ContextVar` 贯穿跨 `await` 协程并在 `finally` 复位，且所有响应（含 4xx/5xx/SSE）均返回 `X-Request-Id`。
- **请求体默认不落盘**：`LOG_PAYLOADS=false` 时仅记录脱敏摘要（`model`、`stream`、`message_count`、`tool_count`、`status_code`、`latency_ms`），不记录 `messages` 内容与 `tools` 定义。
- **递归脱敏**：日志格式化器递归屏蔽 `authorization`/`cookie`/`token`/`access_token`/`refresh_token`/`password`/`secret`/`api_key` 等大小写及分隔符变体键（保留 `prompt_tokens`/`completion_tokens`/`total_tokens` 等 LLM 计数键），并对任意字符串中的 `Bearer <...>` 进行擦除与长度截断。
- **认证头不可覆盖**：`UpstreamClient.build_headers` 始终最后写入 `AuthCredential.auth_headers()`，下游传入的 `Authorization` 或自定义请求头永远无法覆盖认证凭据。
