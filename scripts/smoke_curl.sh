#!/usr/bin/env bash
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"

echo "=== 1. GET /health ==="
curl -sS -i "${BASE_URL}/health"
echo ""

echo "=== 2. GET /v1/models ==="
curl -sS "${BASE_URL}/v1/models"
echo ""

echo "=== 3. POST /v1/chat/completions (non-stream) ==="
curl -sS "${BASE_URL}/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -H "X-Request-Id: curl-smoke-nonstream" \
  -d '{
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "Hello from curl smoke test"}]
  }'
echo ""

echo "=== 4. POST /v1/chat/completions (stream, verify [DONE]) ==="
STREAM_OUT="$(curl -sS -N "${BASE_URL}/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -H "X-Request-Id: curl-smoke-stream" \
  -d '{
    "model": "gpt-4o-mini",
    "stream": true,
    "messages": [{"role": "user", "content": "Stream from curl smoke test"}]
  }')"
printf '%s\n' "${STREAM_OUT}"
DONE_COUNT="$(printf '%s\n' "${STREAM_OUT}" | grep -c '^data: \[DONE\]$' || true)"
if [[ "${DONE_COUNT}" != "1" ]]; then
  echo "ERROR: expected exactly one 'data: [DONE]' line, got ${DONE_COUNT}" >&2
  exit 1
fi
echo "[OK] Confirmed exactly one [DONE] frame."

echo "=== 5. POST /v1/chat/completions (tools) ==="
curl -sS "${BASE_URL}/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -H "X-Request-Id: curl-smoke-tools" \
  -d '{
    "model": "gpt-4o",
    "messages": [{"role": "user", "content": "Call tool"}],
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
echo ""
