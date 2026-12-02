# 测试与验证记录（TESTING）

本文档记录按 **测试先行垂直切片（RED -> GREEN）** 执行的真实测试证据、冒烟验证结果以及当前验证范围边界。所有记录均来自本地实际命令执行输出，无任何伪造内容。

---

## 1. TDD 垂直切片 RED / GREEN 实测记录

### 切片 1：配置与日志（`tests/test_settings.py`、`tests/test_logging.py`）

- **RED（先写测试后运行）**：
  - 命令：`.venv/bin/pytest tests/test_settings.py tests/test_logging.py`
  - 实际结果：收集阶段报错 `2 errors in 0.19s`（`ModuleNotFoundError: No module named 'app'`）。
- **实现**：编写 `app/__init__.py`、`app/settings.py`、`app/logging_setup.py`，并在 `pyproject.toml` 补充 `pythonpath = ["."]` 与 `asyncio_default_fixture_loop_scope = "function"`。
- **GREEN（实现后复测）**：
  - 命令：`.venv/bin/pytest tests/test_settings.py tests/test_logging.py`
  - 实际结果：`34 passed in 0.43s`。

### 切片 2：TTL 缓存与认证提供方（`tests/test_ttl_cache.py`、`tests/test_auth.py`、`tests/test_corp_sso.py`）

- **RED（先写测试后运行）**：
  - 命令：`.venv/bin/pytest tests/test_ttl_cache.py tests/test_auth.py tests/test_corp_sso.py`
  - 实际结果：收集阶段报错 `3 errors in 0.12s`（`ModuleNotFoundError: No module named 'app.cache'`、`No module named 'app.auth'`）。
- **实现**：编写 `app/cache/ttl.py`、`app/auth/base.py`、`app/auth/mock.py`、`app/auth/file_token.py`、`app/auth/corp_sso.py`。
- **GREEN（实现后复测）**：
  - 命令：`.venv/bin/pytest tests/test_ttl_cache.py tests/test_auth.py tests/test_corp_sso.py`
  - 实际结果：`16 passed in 0.28s`（验证 TTL 过期/容量淘汰/单飞加载、10 并发过期刷新、10 并发强制刷新、延迟 401 复用高版本凭据、文件 Token 重读/回调/fail-closed、SSO 默认 fail-closed 与超时/故障不泄密）。

### 切片 3：协议适配器与 SSE 解析器（`tests/test_sse_parser.py`、`tests/test_protocol_adapter.py`）

- **RED（先写测试后运行）**：
  - 命令：`.venv/bin/pytest tests/test_sse_parser.py tests/test_protocol_adapter.py`
  - 实际结果：收集阶段报错 `2 errors in 0.12s`（`ModuleNotFoundError: No module named 'app.adapters'`）。
- **实现**：编写 `app/adapters/sse.py`、`app/adapters/base.py`、`app/adapters/openai_compat.py`。
- **GREEN（实现后复测）**：
  - 命令：`.venv/bin/pytest tests/test_sse_parser.py tests/test_protocol_adapter.py`
  - 实际结果：`10 passed in 0.03s`（验证 2 字节拆分 UTF-8/CRLF/多行 data/注释/EOF、非法 UTF-8 报错、双向模型映射与歧义拒绝、`/v1/models` 重写、并行工具调用增量解析与独立 `reasoning_content`）。

### 切片 4：UpstreamClient、Mock 传输层与 FastAPI 路由（`tests/test_upstream_client.py`、`tests/test_api_routes.py`）

- **RED（先写测试后运行）**：
  - 命令：`.venv/bin/pytest tests/test_upstream_client.py tests/test_api_routes.py`
  - 实际结果：收集阶段报错 `2 errors in 0.43s`（`ModuleNotFoundError: No module named 'app.errors'`、`No module named 'app.main'`）。
- **实现**：编写 `app/errors.py`、`app/upstream/client.py`、`app/upstream/mock.py`、`app/main.py`、`app/__main__.py`。
- **GREEN（实现后复测）**：
  - 命令：`.venv/bin/pytest tests/test_upstream_client.py tests/test_api_routes.py`
  - 实际结果：`10 passed in 0.73s`；随后补充预流式 401 重试成功与 `corp_sso`/`file` fail-closed 路由用例，当时基线全量测试通过 `71 passed in 0.78s`（历史基线）。

### 切片 5：独立审查阻断缺陷回归修复（`tests/test_upstream_client.py`、`tests/test_api_routes.py`、`tests/test_settings.py`、`tests/test_ttl_cache.py`）

- **缺陷 1（流式取消屏蔽与 `UpstreamStream._closed` 时机）**：
  - **RED**：新增原始 ASGI 断连测试（`http.disconnect` 触发于首帧后及生成器开始迭代前，且上游 `aclose()` 含真实 `await asyncio.sleep(0.02)`）以及 `anyio` 取消/直接任务取消/失败后重试测试；执行 `.venv/bin/pytest tests/test_upstream_client.py tests/test_api_routes.py -k "shield or disconnect_before"` -> `3 failed`（未屏蔽取消导致 `aclose()` 未完成）。
  - **实现**：在 `app/upstream/client.py` 与 `app/main.py` 对关闭路径加 `anyio.CancelScope(shield=True)`，`UpstreamStream.aclose()` 仅在底层 `aclose()` 完成后置位 `_closed = True`，并引入 `_ManagedStreamingResponse` 确保在生成器未启动或中途挂起时也能完成清理。
  - **GREEN**：`.venv/bin/pytest tests/test_upstream_client.py tests/test_api_routes.py` -> `14 passed in 0.56s`。
- **缺陷 2（未传可选字段注入 `null`）**：
  - **RED**：新增通过 `httpx.MockTransport` 捕获实际发往上游 JSON 的严格上游测试；执行 `.venv/bin/pytest tests/test_api_routes.py -k "omits_unset_fields"` -> `1 failed`（严格上游因收到注入的 `tools: null` 返回 HTTP 400）。
  - **实现**：`app/main.py` 改为 `body.model_dump(exclude_unset=True)`，仅发送调用方显式提供的字段（保留显式 `stream`、嵌套 `content: null` 及全部额外字段）。
  - **GREEN**：`.venv/bin/pytest tests/test_api_routes.py` -> `9 passed in 0.46s`。
- **缺陷 3（非 ASCII 请求头导致 `hmac.compare_digest` 抛 `TypeError` 返回 500 及非 ASCII 配置键）**：
  - **RED**：新增 `DOWNSTREAM_API_KEY` 可见 ASCII 校验（且不回显密钥）及原始 ASGI 非 ASCII `Authorization`/`X-Api-Key` 字节头测试；执行 `.venv/bin/pytest tests/test_settings.py tests/test_api_routes.py -k "downstream_api_key"` -> `8 failed, 1 passed`（非 ASCII 配置未报错，非 ASCII 请求头返回 HTTP 500）。
  - **实现**：`app/settings.py` 开启 `hide_input_in_errors=True` 并强制 `DOWNSTREAM_API_KEY` 为非空可见 ASCII（`0x21-0x7E`，无空白）；`app/main.py` 按 ASCII 字节调用 `hmac.compare_digest`，非 ASCII 请求头安全返回 HTTP `401`（`invalid_api_key`）。
  - **GREEN**：`.venv/bin/pytest tests/test_settings.py tests/test_api_routes.py` -> `46 passed in 0.54s`。
- **补充修复（`TTLCache._key_locks` 生命周期有界化）**：
  - **RED**：新增多 key 加载、loader 异常与任务取消后的 `_key_locks` 释放测试；执行 `.venv/bin/pytest tests/test_ttl_cache.py` -> `1 failed, 4 passed`（50 个不同 key 后残留 50 个锁）。
  - **实现**：`app/cache/ttl.py` 使用引用计数 `_KeyLockState`，所有等待者退出后自动移除锁条目。
  - **GREEN**：全量回归 `.venv/bin/pytest` -> `85 passed in 0.88s`。

---

## 2. 冒烟验证（真实本机 `127.0.0.1` HTTP 服务）

### Python `httpx` 冒烟脚本

- 命令：`.venv/bin/python scripts/smoke.py --spawn`（等价于 `uv run python scripts/smoke.py --spawn`）
- 实际验证通过项：
  - `GET /health` -> HTTP 200、`X-Request-Id` 回显、`status == "ok"`
  - `GET /v1/models` -> 返回下游映射别名 `['gpt-4o-mini', 'gpt-4o']`
  - `POST /v1/chat/completions`（非流式）-> 返回 `[synthetic-mock]` 合成回复与独立 `reasoning_content`
  - `POST /v1/chat/completions`（SSE 流式）-> 正常增量输出并确认 `[DONE]` 仅出现 1 次
  - `POST /v1/chat/completions`（非流式 + SSE 并行 `tools`）-> 返回 2 个工具调用且流式增量 `arguments` 可完整反序列化，`[DONE]` 仅出现 1 次

### `curl` 冒烟脚本

- 命令：在 `127.0.0.1:18765` 启动 `.venv/bin/python -m app` 后运行 `BASE_URL=http://127.0.0.1:18765 bash scripts/smoke_curl.sh`
- 实际结果：5 项接口调用全部返回 200，脚本确认 `^data: \[DONE\]$` 恰好匹配 1 次（退出码 0）。

---

## 3. 复现命令

```bash
# 安装锁定依赖
uv sync --frozen

# 运行全部单元测试与 ASGI 集成测试（不访问外网）
uv run pytest

# 运行代码质量与格式检查
uv run ruff check .
uv run ruff format --check .

# 运行本机真实端口冒烟测试
uv run python scripts/smoke.py --spawn
```

---

## 4. 独立复核

- **修复前历史独立复核（切片 1-4 基线）**：
  - 在 Python 3.14 与 Python 3.11 的独立虚拟环境中，分别执行锁定依赖安装与全量测试，结果均为 `71 passed`。
  - 重新执行 Ruff lint、格式检查、Python 自动起停冒烟脚本，以及独立的 localhost HTTP 验收（健康、模型列表、文本、SSE、工具调用、请求 ID），均通过。
  - 公开候选文件扫描未发现高置信度密钥、私人主目录路径或分享会话链接；自动扫描不能代替人工审查。
  - Docker 容器构建**尚未验证**：当前用户无权连接本机 Docker socket。未为此修改系统权限或提升权限。
- **切片 5 回归修复后独立复核**：
  - Python 3.14 与独立 Python 3.11 环境分别安装锁定依赖、执行全量测试，均为 `85 passed`。
  - `uv run ruff check .` 与 `uv run ruff format --check .`：全部通过。
  - `uv run python scripts/smoke.py --spawn`：`ALL SMOKE CHECKS PASSED`。
  - 再次扫描公开候选文件，未发现高置信度密钥、私人主目录路径或分享会话链接。

## 5. 验证边界说明（已验证 vs 未验证 TODO）

- **已验证**：
  - 全部 85 项本地单元测试、原始 ASGI 断连/非 ASCII 请求头测试、路由与生命周期测试（基于 `httpx.MockTransport`、`httpx.ASGITransport` 及直接 ASGI 调用）、本机回环 `uvicorn` 冒烟脚本与 `ruff` 静态检查。
- **未验证（显式 TODO）**：
  - Docker 镜像构建与容器内运行（本机 Docker socket 权限受限）。
  - 真实 `UPSTREAM_MODE=http` 对真实企业上游服务的连通性、错误码与协议细节。
  - 真实企业 Token 刷新接口与真实企业 SSO 登录实现。
  - 真实 Code Agent 客户端对真实企业模型的端到端长对话、工具调用与异常恢复回归测试。
