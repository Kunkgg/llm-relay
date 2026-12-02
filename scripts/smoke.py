#!/usr/bin/env python3
"""Reproducible localhost smoke test for llm-relay using httpx.

Exercises an actual running HTTP server over 127.0.0.1:
1. GET /health
2. GET /v1/models
3. POST /v1/chat/completions (non-stream text + reasoning_content)
4. POST /v1/chat/completions (SSE stream text + reasoning_content + [DONE] once)
5. POST /v1/chat/completions (non-stream & SSE parallel tool calls + [DONE] once)

Usage:
  uv run python scripts/smoke.py --spawn
  uv run python scripts/smoke.py --base-url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from typing import Any

import httpx


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_health(base_url: str, timeout_sec: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_sec
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(f"{base_url}/health", timeout=1.0)
            if resp.status_code == 200:
                return
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(0.15)
    raise RuntimeError(f"Server did not become healthy at {base_url}: {last_err}")


def _parse_sse_lines(raw_text: str) -> list[str]:
    events: list[str] = []
    data_lines: list[str] = []
    for line in raw_text.splitlines():
        if line == "":
            if data_lines:
                events.append("\n".join(data_lines))
                data_lines.clear()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            val = line[5:]
            if val.startswith(" "):
                val = val[1:]
            data_lines.append(val)
    if data_lines:
        events.append("\n".join(data_lines))
    return events


def run_smoke(base_url: str, api_key: str | None = None) -> None:
    headers: dict[str, str] = {"X-Request-Id": "smoke-local-check"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    with httpx.Client(base_url=base_url, timeout=15.0) as client:
        # 1. Health
        r_health = client.get("/health", headers={"X-Request-Id": "smoke-health"})
        assert r_health.status_code == 200, f"/health failed: {r_health.status_code}"
        assert r_health.headers.get("x-request-id") == "smoke-health"
        assert r_health.json()["status"] == "ok"
        print("[OK] GET /health ->", r_health.json())

        # 2. Models
        r_models = client.get("/v1/models", headers=headers)
        assert r_models.status_code == 200, f"/v1/models failed: {r_models.status_code}"
        models_body = r_models.json()
        model_ids = [m["id"] for m in models_body["data"]]
        assert "gpt-4o-mini" in model_ids, f"Expected gpt-4o-mini in {model_ids}"
        print("[OK] GET /v1/models ->", model_ids)

        # 3. Non-stream chat completion
        r_chat = client.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o-mini",
                "messages": [{"role": "user", "content": "Say hello from smoke test"}],
            },
        )
        assert r_chat.status_code == 200, f"non-stream chat failed: {r_chat.status_code}"
        chat_body = r_chat.json()
        msg = chat_body["choices"][0]["message"]
        assert chat_body["model"] == "gpt-4o-mini"
        assert msg["content"] and msg["reasoning_content"]
        print("[OK] POST /v1/chat/completions (non-stream) ->", msg["content"])

        # 4. Stream chat completion
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": "Stream smoke test"}],
            },
        ) as r_stream:
            assert r_stream.status_code == 200, f"stream chat failed: {r_stream.status_code}"
            assert r_stream.headers["content-type"].startswith("text/event-stream")
            raw_sse = r_stream.read().decode("utf-8")

        events = _parse_sse_lines(raw_sse)
        done_count = sum(1 for e in events if e.strip() == "[DONE]")
        assert done_count == 1, f"Expected [DONE] once, saw {done_count}"
        streamed_content: list[str] = []
        streamed_reasoning: list[str] = []
        for ev in events:
            if ev.strip() == "[DONE]":
                continue
            chunk = json.loads(ev)
            delta = chunk["choices"][0]["delta"]
            if delta.get("content"):
                streamed_content.append(delta["content"])
            if delta.get("reasoning_content"):
                streamed_reasoning.append(delta["reasoning_content"])
        assert "".join(streamed_content) and "".join(streamed_reasoning)
        print("[OK] POST /v1/chat/completions (stream) ->", "".join(streamed_content), "[DONE] x1")

        # 5. Tool calls (non-stream + stream)
        tools_payload: list[dict[str, Any]] = [
            {
                "type": "function",
                "function": {
                    "name": "lookup_doc",
                    "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_status",
                    "parameters": {"type": "object", "properties": {"service": {"type": "string"}}},
                },
            },
        ]
        r_tools = client.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o",
                "messages": [{"role": "user", "content": "Run tools"}],
                "tools": tools_payload,
            },
        )
        assert r_tools.status_code == 200
        tool_calls = r_tools.json()["choices"][0]["message"]["tool_calls"]
        assert len(tool_calls) == 2
        print(
            "[OK] POST /v1/chat/completions (tools non-stream) ->",
            [t["function"]["name"] for t in tool_calls],
        )

        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o",
                "stream": True,
                "messages": [{"role": "user", "content": "Stream tools"}],
                "tools": tools_payload,
            },
        ) as r_tools_stream:
            assert r_tools_stream.status_code == 200
            raw_tools_sse = r_tools_stream.read().decode("utf-8")

        tool_events = _parse_sse_lines(raw_tools_sse)
        assert sum(1 for e in tool_events if e.strip() == "[DONE]") == 1
        arg_buffers: dict[int, list[str]] = {0: [], 1: []}
        for ev in tool_events:
            if ev.strip() == "[DONE]":
                continue
            chunk = json.loads(ev)
            for tc in chunk["choices"][0]["delta"].get("tool_calls", []):
                fn = tc.get("function", {})
                if "arguments" in fn:
                    arg_buffers[tc["index"]].append(fn["arguments"])
        parsed_args = {idx: json.loads("".join(parts)) for idx, parts in arg_buffers.items()}
        print("[OK] POST /v1/chat/completions (tools stream) ->", parsed_args, "[DONE] x1")


def main() -> None:
    parser = argparse.ArgumentParser(description="Smoke-test a local llm-relay instance.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--api-key", default=None)
    parser.add_argument(
        "--spawn",
        action="store_true",
        help="Spawn `python -m app` on an ephemeral 127.0.0.1 port for self-contained testing.",
    )
    args = parser.parse_args()

    proc: subprocess.Popen[str] | None = None
    base_url = args.base_url.rstrip("/")
    try:
        if args.spawn:
            port = _find_free_port()
            base_url = f"http://127.0.0.1:{port}"
            env = os.environ.copy()
            env["HOST"] = "127.0.0.1"
            env["PORT"] = str(port)
            env.setdefault("UPSTREAM_MODE", "mock")
            env.setdefault("AUTH_PROVIDER", "mock")
            proc = subprocess.Popen(
                [sys.executable, "-m", "app"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            _wait_for_health(base_url)

        run_smoke(base_url, api_key=args.api_key)
        print("ALL SMOKE CHECKS PASSED")
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


if __name__ == "__main__":
    main()
