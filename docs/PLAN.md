# 实现计划与阶段清单（PLAN）

本文档记录 `llm-relay` 的分阶段交付清单、对应实现文件与测试覆盖情况。

## 阶段一：配置、日志与启动入口

- [x] `app/settings.py`：`Settings` 支持 `HOST`（默认 `127.0.0.1`）、`PORT`、`UPSTREAM_BASE_URL`、`AUTH_PROVIDER`（`mock`/`file`/`corp_sso`）、`UPSTREAM_MODE`（`mock`/`http`）、`TOKEN_FILE_PATH`、`TOKEN_REFRESH_MARGIN_SEC`、`MODEL_MAP_JSON`、`MODELS_CACHE_TTL_SEC`、`MODELS_CACHE_MAX_SIZE`、`UPSTREAM_TIMEOUT_SEC`、`CORP_SSO_USERNAME`/`PASSWORD`（`SecretStr`）、`DOWNSTREAM_API_KEY`（`SecretStr`）及日志配置。
- [x] 严格校验非法枚举、非法 URL、非法或歧义 `MODEL_MAP_JSON`、非法数值/超时/容量边界；`repr`/`str`/`safe_summary` 不打印密钥。
- [x] `app/logging_setup.py`：跨 `await` 与并发安全的 `request_id` `ContextVar`（请求结束后复位）、请求 ID 清洗限长、递归敏感键脱敏、任意字符串 `Bearer` 擦除、长值截断、默认禁用 payload 日志、支持 JSON/文本及可选轮转文件。
- [x] `app/__main__.py`：支持 `uv run python -m app` 离线默认启动并遵循 `HOST`/`PORT`。
- [x] 对应测试：`tests/test_settings.py`、`tests/test_logging.py`。

## 阶段二：有界 TTL 缓存与认证契约

- [x] `app/cache/ttl.py`：异步安全有界 `TTLCache`，支持可注入单调时钟、过期清理、LRU 淘汰、`invalidate` 与按 key 单飞 `get_or_set`。
- [x] `app/auth/base.py`：`AuthCredential`（屏蔽密钥 `repr`/`str`、显式 UTC POSIX 秒级 `expires_at`）、`AuthProvider` 契约与代际感知的 `SingleFlightAuthProvider`。
- [x] `app/auth/mock.py`：`MockAuthProvider` 离线模拟刷新；通过 10 并发过期、10 并发强制刷新与延迟旧凭据 401 测试。
- [x] `app/auth/file_token.py`：`FileTokenAuthProvider` 读取 `{access_token, expires_at}`，不虚构真实刷新协议，支持重读文件与可注入 `refresh_callback` 边界，否则明确 fail-closed。
- [x] 对应测试：`tests/test_ttl_cache.py`、`tests/test_auth.py`。

## 阶段三：协议适配器与健壮 SSE 解析器

- [x] `app/adapters/base.py` & `app/adapters/openai_compat.py`：`ProtocolAdapter` 契约与 `OpenAICompatAdapter`（双向模型映射、拒绝歧义别名、`/v1/models` 别名重写、`tools`/`tool_choice`/`tool_calls` 与并行工具调用增量透传、独立 `reasoning_content` 透传、保留 `usage` 及未知字段）。
- [x] `app/adapters/sse.py`：增量 `SSEParser`，覆盖分块 UTF-8、跨块 CRLF、多行 `data:`、注释、事件分隔符、EOF 刷新与非法 UTF-8 显式报错。
- [x] 对应测试：`tests/test_sse_parser.py`、`tests/test_protocol_adapter.py`。

## 阶段四：UpstreamClient、Mock 传输层与 FastAPI 应用

- [x] `app/errors.py`：安全客户端错误模型与 OpenAI 风格错误体构造（不泄露上游原始响应与异常细节）。
- [x] `app/upstream/client.py`：`UpstreamClient` 连接池/超时、请求头扩展钩子与认证头不可覆盖保证、非流式与预流式 401 仅重试一次、流式 `asynccontextmanager` 显式生命周期管理。
- [x] `app/upstream/mock.py`：`MockUpstreamTransport`（`httpx.AsyncBaseTransport`）与 `http` 模式复用同一中继管道，提供确定性模型列表、非流式/SSE 文本与 `reasoning_content`、并行工具调用模拟。
- [x] `app/main.py`：`AppState` 数据类、`create_app` 可注入工厂、`lifespan` 资源回收、`GET /health`、`GET /v1/models`、`POST /v1/chat/completions`、可选常量时间 `DOWNSTREAM_API_KEY` 校验、全响应携带 `X-Request-Id`。
- [x] 对应测试：`tests/test_upstream_client.py`、`tests/test_api_routes.py`。

## 阶段五：可替换 SSO 边界与企业适配交接

- [x] `app/auth/corp_sso.py`：`SsoLoginClient` 接口、`UnimplementedCorpSsoClient`（fail-closed）、`MockSsoLoginClient`（离线并发/超时/失败测试）与 `CorpSsoPasswordAuthProvider`。
- [x] `docs/ADAPTATION.md` 与 `docs/ARCHITECTURE.md`：完整记录精确改造文件/类/钩子、配置矩阵、契约不变量与安全清单。
- [x] 对应测试：`tests/test_corp_sso.py`、`tests/test_api_routes.py`。

## 阶段六：工程交付、冒烟验证与 CI

- [x] `scripts/smoke.py` 与 `scripts/smoke_curl.sh`：针对真实本机 `127.0.0.1` 服务验证 `/health`、`/v1/models`、非流式、SSE 流式（确认 `[DONE]` 仅一次）与工具调用。
- [x] `Dockerfile`、`.dockerignore`、`.github/workflows/ci.yml`（`uv sync --frozen` / `ruff check` / `pytest`）、`.env.example`、`.gitignore`。
- [x] `docs/TESTING.md`：记录真实 TDD RED/GREEN 证据与测试结论。

## 阶段七：企业私有集成（公开仓库之外，TODO）

- [ ] 在公开 Git 之外实现企业私有 `ProtocolAdapter` / `HeaderHook`（如存在非标字段或必填业务头）。
- [ ] 在公开 Git 之外实现企业私有 `SsoLoginClient` 或外部 Token 刷新机制。
- [ ] 使用真实企业测试环境完成端到端契约验证与真实 Code Agent 回归测试。
