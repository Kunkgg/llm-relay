# llm-relay

本地优先（mock-first）、OpenAI 兼容的轻量级 LLM 中继服务。项目采用清晰的可注入契约将认证（`AuthProvider`）、协议适配（`ProtocolAdapter`）与上游调用（`UpstreamClient`）解耦，默认配置下**完全离线运行、无需任何真实凭据**。

> **公开仓库声明（重要）**
> - 本仓库仅包含模拟/合成（mock / synthetic）数据与通用协议实现，不包含任何真实企业名称、内部接口地址、真实凭据、个人数据或私有逆向细节。
> - 本项目依据通用任务清单实现，不声称已验证任何真实企业上游接口契约或真实 Code Agent 线上集成。
> - 真实企业上游适配（真实端点、私有请求头、Token 刷新协议、SSO 登录流程、真实抓包夹具）**必须保存在公开 Git 仓库之外**，详见 [docs/ADAPTATION.md](docs/ADAPTATION.md)。

## 核心特性

- **默认离线可用**：`UPSTREAM_MODE=mock` + `AUTH_PROVIDER=mock`，使用与真实 `http` 模式完全一致的 `UpstreamClient -> AuthProvider -> ProtocolAdapter -> FastAPI` 调用链。
- **OpenAI 兼容接口**：提供 `GET /health`、`GET /v1/models`（带 TTL 缓存与单飞加载）、`POST /v1/chat/completions`（支持非流式、SSE 流式、`tools`/`tool_choice`/`tool_calls` 并行工具调用及独立透传 `reasoning_content`）。
- **并发单飞认证与 401 重试**：支持 `mock`、`file`、`corp_sso`（默认 fail-closed）三种认证模式；基于版本号（generation）的 single-flight 机制防止并发过期、并发 401 或延迟 401 引发刷新风暴；上游 401 仅重试一次。
- **健壮的 SSE 流式管道**：增量 UTF-8 解码，兼容跨包拆分、CRLF/LF、多行 `data:`、注释与 EOF 刷新；流式响应在向下游发送 HTTP `200` 前先建立上游连接并完成预流式 401 重试；确保 `[DONE]` 仅输出一次，异常或客户端断开时显式关闭上游连接。
- **默认安全边界**：默认仅监听本机回环 `127.0.0.1`；所有响应与错误携带清洗后的 `X-Request-Id`；日志默认不记录 `messages`/`tools` 请求体，并递归脱敏敏感键与 `Bearer` 字符串；下游响应永不泄露上游原始错误体或密钥。

## 快速开始

### 1. 克隆并安装依赖

```bash
git clone https://github.com/Kunkgg/llm-relay.git
cd llm-relay
uv sync --frozen
```

### 2. （可选）准备本地配置

默认配置即可完全离线启动，无需创建 `.env`。如需自定义本地参数，可复制示例文件：

```bash
cp .env.example .env
```

### 3. 启动本地服务

方式一（推荐，自动读取 `HOST` 与 `PORT`，默认 `127.0.0.1:8000`）：

```bash
uv run python -m app
```

方式二（使用 `uvicorn` 工厂方式启动）：

```bash
uv run uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
```

## 快速验证（curl 与冒烟脚本）

### 一键 Python 冒烟脚本（自动在本地空闲端口起停服务）

```bash
uv run python scripts/smoke.py --spawn
```

如果已在 `127.0.0.1:8000` 启动服务，也可直接执行：

```bash
uv run python scripts/smoke.py --base-url http://127.0.0.1:8000
bash scripts/smoke_curl.sh
```

### 手动 curl 示例

- 健康检查：

```bash
curl -i http://127.0.0.1:8000/health
```

- 模型列表（展示下游别名映射结果）：

```bash
curl -s http://127.0.0.1:8000/v1/models
```

- 非流式对话（返回合成 mock 响应与独立 `reasoning_content`）：

```bash
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "X-Request-Id: demo-nonstream-1" \
  -d '{
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "Hello llm-relay"}]
  }'
```

- SSE 流式对话（确认仅返回一次 `data: [DONE]`）：

```bash
curl -N http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "X-Request-Id: demo-stream-1" \
  -d '{
    "model": "gpt-4o-mini",
    "stream": true,
    "messages": [{"role": "user", "content": "Stream hello"}]
  }'
```

- 工具调用（支持并行 `tools`）：

```bash
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gpt-4o",
    "messages": [{"role": "user", "content": "Query weather"}],
    "tools": [
      {
        "type": "function",
        "function": {
          "name": "get_weather",
          "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}}
          }
        }
      }
    ]
  }'
```

## 安全使用须知

- **仅限本机回环默认运行**：默认 `HOST=127.0.0.1`，**请勿直接暴露到公网**。
- **跨主机绑定保护**：如确需在受信任内网监听非回环地址，请务必设置 `DOWNSTREAM_API_KEY`（仅允许非空可见 ASCII `0x21-0x7E`、无空白字符；配置校验错误不回显密钥，服务端以 ASCII 字节执行常量时间比对 `hmac.compare_digest` 校验 `/v1/*` 请求，非 ASCII 请求头安全返回 `401`，`/health` 保持无密钥访问且不泄露配置敏感信息）。
- **严禁提交真实凭据**：`.gitignore` 已忽略 `.env`、`*token*.json`、日志与私有目录，但仍请在提交前人工核查 `git status` 与 `git diff`。

## 文档索引

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)：系统架构、核心契约、并发单飞与 SSE 生命周期设计
- [docs/ADAPTATION.md](docs/ADAPTATION.md)：企业私有适配交接指南（文件/类/钩子定位、配置矩阵、验收步骤与安全清单）
- [docs/PLAN.md](docs/PLAN.md)：分阶段实现路线图与完成状态清单
- [docs/TESTING.md](docs/TESTING.md)：TDD 垂直切片 RED/GREEN 实测记录、测试矩阵与未验证项说明
