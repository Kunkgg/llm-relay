# 企业私有适配交接指南（ADAPTATION）

> **重要边界声明**
> - 本公开仓库仅使用**合成/模拟（mock / synthetic）数据**验证本地框架行为，**不包含**任何真实企业名称、内部域名/端点、抓包数据、凭据或逆向协议。
> - 本项目依据结构化任务清单实现，**尚未**针对任何真实企业上游或真实 Code Agent 线上环境执行过契约验证。
> - **所有真实企业适配代码、真实配置文件、Token 文件与测试夹具必须保存在公开 Git 仓库之外**（例如独立私有仓库、私有补丁目录或外部 Python 包）。

---

## 1. 企业私有改造精确切入点（文件 / 类 / 钩子）

以下列出将 `llm-relay` 接入真实企业上游时需要替换或扩展的精确位置，尽量避免修改路由主干 `app/main.py`：

### 1.1 模型列表与别名映射

- **配置入口**：`app/settings.py` -> `Settings.model_map_json`（环境变量 `MODEL_MAP_JSON`）与 `parse_strict_model_map`。
- **协议转换点**：
  - `app/adapters/base.py` -> `ProtocolAdapter.build_models_request`、`ProtocolAdapter.parse_models_response`
  - `app/adapters/openai_compat.py` -> `OpenAICompatAdapter.build_models_request`、`OpenAICompatAdapter.parse_models_response`
- **企业定制做法**：
  - 若上游模型列表路径不是 `/v1/models`，或响应结构不是 `{"object": "list", "data": [{"id": ...}]}`，请继承 `OpenAICompatAdapter`（或实现 `ProtocolAdapter`）覆写 `build_models_request` 与 `parse_models_response`，再通过 `create_app(protocol_adapter=...)` 注入。

### 1.2 对话请求、响应与 SSE 事件映射

- **协议转换点**：
  - `app/adapters/openai_compat.py` -> `OpenAICompatAdapter.build_chat_request`、`parse_chat_response`、`parse_chat_stream_event`
  - `app/adapters/sse.py` -> `SSEParser`（已处理分块 UTF-8、CRLF、多行 `data:`、注释、EOF）
- **企业定制做法**：
  - 若上游接口路径不是 `/v1/chat/completions`，或字段命名（如思维链字段名、工具调用嵌套结构、流结束标记）与 OpenAI 存在差异，在私有 `ProtocolAdapter` 子类中完成映射。
  - **严格约束**：
    - `reasoning_content` 必须与 `content` 保持分离（仅透传，不要拼接到 `content`）。
    - 流式 `tool_calls` 必须按 `(choice.index, tool_call.index)` 仅输出增量 `arguments`，不得重复下发累计字符串。
    - 保留未知 OpenAI 兼容字段（如 `usage`、`system_fingerprint`、`tool_choice`、`seed` 等）；发往上游的对话请求采用 `exclude_unset=True`，调用方未提供的 `tools`/`tool_choice`/`stream` 不会以 `null`/默认值注入，而显式传入字段、嵌套 `null`（如 `content: null`）与扩展字段均原样透传。

### 1.3 企业定制 HTTP 请求头

- **非认证业务头扩展点**：
  - `app/upstream/client.py` -> `HeaderHook` 回调（签名 `(UpstreamRequest, request_id: str) -> dict[str, str]`）与 `UpstreamClient.build_headers`。
  - 通过 `create_app(header_hook=...)` 注入固定租户头、链路追踪头、来源标识等。
- **认证相关附加头扩展点**：
  - `app/auth/base.py` -> `AuthCredential.extra_headers`（随凭据生命周期一起更新，且 `repr`/`str` 自动隐藏其值）。
- **请求头优先级契约（强制不变量）**：
  1. `UpstreamRequest.headers`（最低优先级）
  2. `header_hook(request, request_id)`
  3. 中继自动注入的 `X-Request-Id` 与 `Accept`
  4. `AuthCredential.auth_headers()`（最高优先级，始终最后覆盖写入）
  - 下游客户端发来的任意请求头（包括 `Authorization`）**不会**透传覆盖上游认证头。

### 1.4 Token 文件认证与刷新边界

- **精确位置**：`app/auth/file_token.py` -> `FileTokenAuthProvider` 与可选注入的 `refresh_callback: RefreshCallback`。
- **注入方式**：`create_app(file_refresh_callback=...)` 或直接传入自定义 `auth_provider`。
- **文件格式契约**：本地 JSON 文件，至少包含：
  ```json
  {
    "access_token": "replace-with-local-token",
    "expires_at": 1799999999,
    "token_type": "Bearer"
  }
  ```
  其中 `expires_at` 支持 UTC POSIX 秒级时间戳（数字）或 ISO-8601 时间字符串（如 `2026-12-31T23:59:59Z`）。
- **明确边界与局限（不做虚假承诺）**：
  - `FileTokenAuthProvider` **不会**自动后台刷新 Token，也**未**实现文件系统监听器（file watcher）或原子文件写入（atomic write）。
  - 当 Token 过期（或进入 `TOKEN_REFRESH_MARGIN_SEC` 提前刷新窗口），或者上游返回 401 时，提供方会先重新读取磁盘文件；若文件仍为过期/相同被拒 Token 且未注入 `refresh_callback`，将直接 fail-closed 返回 `AuthExpiredError`（401）或 `AuthRefreshError`（401），绝不伪造成功。
  - 若使用外部脚本/守护进程更新 Token 文件，建议外部脚本采用「写入临时文件 -> `chmod 600` -> `mv` 原子替换」方式避免读到半写 JSON，并将 Token 文件权限严格限制为仅当前用户可读（`chmod 600`）。

### 1.5 企业 SSO 登录适配

- **精确位置**：
  - `app/auth/corp_sso.py` -> `SsoLoginClient`（抽象类）、`CorpSsoPasswordAuthProvider`（已内建 single-flight 与超时控制）、`UnimplementedCorpSsoClient`（默认 fail-closed）。
- **企业定制做法**：
  - 在公开仓库之外实现 `SsoLoginClient.login(username=..., password=...) -> AuthCredential` 与 `aclose()`，并在私有启动入口中通过 `create_app(sso_login_client=PrivateCorpSsoClient(...))` 注入。
  - 异常中严禁包含明文用户名、密码、Cookie 或原始响应体。

---

## 2. 关键契约说明

### 2.1 模型映射方向与歧义策略

- **映射方向**：`MODEL_MAP_JSON` 定义的是 **`下游别名 -> 上游模型 ID`**（例如 `{"gpt-4o-mini": "upstream-chat-mini"}`）。
- **双向一致性**：
  - 下游发请求时：`下游别名 -> 上游模型 ID`（未命中映射表时按原值透传）。
  - 返回 `/v1/models` 与对话响应/SSE 分片时：`上游模型 ID -> 下游别名`。
- **歧义策略**：`Settings` 与 `OpenAICompatAdapter` 均**严格拒绝**重复 JSON 键以及多个下游别名映射到同一个上游模型 ID（保证 1 对 1 可逆映射，避免 `/v1/models` 反向重写产生不确定性）。

### 2.2 Token 过期与 401 刷新竞态契约

- `AuthCredential.expires_at` 统一为 **UTC POSIX 秒级浮点数**；当 `expires_at - TOKEN_REFRESH_MARGIN_SEC <= now` 即视为需要刷新。
- `UpstreamClient` 在非流式及**预流式**请求遇到 HTTP `401` 时：
  1. 先关闭失败的 `httpx.Response`。
  2. 调用 `auth_provider.get_credential(force_refresh=True, rejected_version=cred.version, rejected_credential=cred)`。
  3. 仅重试 **1 次**；若第二次仍为 `401`，抛出安全的 `UpstreamAuthError`（HTTP 401，错误码 `upstream_auth_failed`），不泄露上游原始响应体。
- `SingleFlightAuthProvider` 保证并发 401 只触发一次刷新，且迟到的旧凭据 401 不会误刷新已经更新的高版本凭据。

### 2.3 SSE 失败语义

- **建立响应前（Pre-stream）**：401 重试、认证失败、上游 4xx/5xx、连接失败、超时均返回标准 HTTP JSON 错误（401/429/502/504 等），**不发送** `200 text/event-stream`。
- **建立响应后（Mid-stream）**：不进行重试；若遇到非法 UTF-8、畸形 SSE JSON、上游 error 事件或网络中断，向下游写入一条安全 OpenAI 风格错误帧（仅含安全提示与 `request_id`），紧接着写入一次 `data: [DONE]`，并在 `finally` 中关闭上游流。

---

## 3. Mock 与 Real 配置矩阵（含 Fail-Closed 行为）

- **`UPSTREAM_MODE=mock` + `AUTH_PROVIDER=mock`（默认）**
  - 完全离线运行，无需任何凭据；所有请求经过完整中继管道与 `MockUpstreamTransport`，返回带 `[synthetic-mock]` 标识的确定性响应。
- **`UPSTREAM_MODE=mock` + `AUTH_PROVIDER=file`**
  - 离线模拟上游 + 本地 Token 文件校验；若未设置 `TOKEN_FILE_PATH`、文件不存在、JSON 非法 -> 500 `auth_configuration_error`；若 Token 过期且无 `refresh_callback` -> 401 `auth_token_expired`（fail-closed）。
- **`UPSTREAM_MODE=mock` + `AUTH_PROVIDER=corp_sso`**
  - 未注入私有 `SsoLoginClient` 时 -> 501 `auth_not_implemented`（fail-closed）；注入 `MockSsoLoginClient` 可本地演练 SSO 并发单飞与失败恢复。
- **`UPSTREAM_MODE=http` + `AUTH_PROVIDER=file`**
  - 连接真实 `UPSTREAM_BASE_URL` 并读取本地 Token 文件；文件缺失/过期/401 未更新时严格 fail-closed，不会伪造成功响应。
- **`UPSTREAM_MODE=http` + `AUTH_PROVIDER=corp_sso`**
  - 需在公开仓库外注入真实 `SsoLoginClient` 及本地私有 `CORP_SSO_USERNAME`/`CORP_SSO_PASSWORD`；未注入客户端时直接返回 501 `auth_not_implemented`（fail-closed）。
- **`UPSTREAM_MODE=http` + `AUTH_PROVIDER=mock`**
  - 仅用于联调无需真实鉴权的本地测试上游；禁止用于真实生产环境。

---

## 4. 渐进式企业接入验收步骤

建议按以下顺序逐步验证，每一步通过后再进入下一步：

1. **阶段 A（本仓库已完成）**：在默认 `mock + mock` 模式下运行 `uv run pytest`、`uv run ruff check .` 与 `uv run python scripts/smoke.py --spawn`，确认本地基线全绿。
2. **阶段 B（本地文件 Token 联调）**：在公开仓库外准备临时 Token 文件（权限 `600`），配置 `UPSTREAM_MODE=http`、`AUTH_PROVIDER=file`、`UPSTREAM_BASE_URL` 与 `MODEL_MAP_JSON`，先验证 `GET /health` 与 `GET /v1/models` 别名映射正确。
3. **阶段 C（非流式文本与字段兼容）**：调用 `POST /v1/chat/completions`（`stream=false`），核对请求头、模型映射、`usage`、`reasoning_content` 分离透传以及日志无明文敏感信息。
4. **阶段 D（SSE 流式与并行工具调用）**：调用 `stream=true` 的普通对话与多工具 `tools` 请求，确认首个 chunk 延迟正常（无整包缓冲）、增量 `arguments` 无重复拼接、且仅出现一次 `data: [DONE]`。
5. **阶段 E（401 刷新与私有 SSO 接入）**：接入私有 `SsoLoginClient` 或 `refresh_callback`，使用故意失效的旧 Token 验证单次 401 重试、并发 401 单飞刷新，以及两次 401 后的安全失败响应。
6. **阶段 F（真实 Code Agent 回归，当前 TODO）**：将真实 Code Agent 客户端指向本地 `http://127.0.0.1:8000/v1`，完成多轮对话、并行工具调用、思维链展示、取消中断与错误恢复的端到端回归测试。

---

## 5. 当前已完成 vs 未验证项

### 已在本仓库完成并验证

- 离线 `mock` 全链路（配置校验、脱敏日志、TTL 缓存、并发单飞认证、OpenAI 协议适配、SSE 增量解析、`UpstreamClient`、FastAPI 路由与生命周期）。
- 覆盖 85 个自动化用例的 `pytest` 测试套件、`ruff` 静态检查，以及针对真实 localhost `uvicorn` 进程的 Python 与 `curl` 冒烟脚本。

### 尚未验证（明确 TODO）

- 真实企业上游接口契约、自定义业务请求头、私有错误码与限流策略。
- 真实企业 Token 刷新协议与真实企业 SSO 登录客户端（需在公开 Git 仓库外实现）。
- 真实 Code Agent 客户端对真实企业上游的端到端长对话、工具调用与断流回归测试。

---

## 6. 安全核查清单（提交与部署前必检）

- 严禁将 `.env`、真实 Token JSON 文件、真实 Cookie/密码、真实内部 URL、公司名称或真实抓包测试夹具提交到任何公开 Git 仓库。
- 生产/内网本地运行时保持 `LOG_PAYLOADS=false`，防止提示词、代码片段或工具参数落盘。
- 本地 Token 文件与日志文件目录权限设置为仅属主可访问（如 `chmod 600` / `chmod 700`）。
- 默认保持 `HOST=127.0.0.1`；不要将本服务直接暴露在公网；若必须在受信任内网跨机访问，必须配置高强度随机 `DOWNSTREAM_API_KEY`（非空可见 ASCII `0x21-0x7E`，无空白字符）并在前置反代启用 TLS。
- 定期检查自定义 `ProtocolAdapter` 与 `SsoLoginClient` 异常路径，确保绝不把上游原始响应体或异常堆栈拼接到客户端返回消息中。
