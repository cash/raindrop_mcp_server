#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="${ENV_FILE:-.env}"

if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

HOST="${HOST:-localhost}"
PORT="${PORT:-8000}"
#MCP_URL="${MCP_URL:-http://${HOST}:${PORT}/mcp}"

# HOST is the server bind address. MCP_HOST is the address curl connects to.
MCP_HOST="${MCP_HOST:-localhost}"
MCP_URL="${MCP_URL:-http://${MCP_HOST}:${PORT}/mcp}"

INIT_BODY_FILE="$(mktemp)"
INIT_HEADERS_FILE="$(mktemp)"
trap 'rm -f "$INIT_BODY_FILE" "$INIT_HEADERS_FILE"' EXIT

curl -sS \
  -D "$INIT_HEADERS_FILE" \
  -o "$INIT_BODY_FILE" \
  -X POST "$MCP_URL" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  --data '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
      "protocolVersion": "2025-06-18",
      "capabilities": {},
      "clientInfo": {
        "name": "raindrop-mcp-curl-test",
        "version": "1.0.0"
      }
    }
  }'

SESSION_ID=$(
  awk '
    BEGIN { IGNORECASE=1 }
    /^mcp-session-id:/ {
      value = $0
      sub(/^[^:]+:[[:space:]]*/, "", value)
      sub(/\r$/, "", value)
      print value
      exit
    }
  ' "$INIT_HEADERS_FILE"
)

if [[ -z "$SESSION_ID" ]]; then
  echo "Error: MCP server did not return an Mcp-Session-Id header." >&2
  echo "Initialization response headers:" >&2
  cat "$INIT_HEADERS_FILE" >&2
  echo "Initialization response body:" >&2
  cat "$INIT_BODY_FILE" >&2
  exit 1
fi

curl -sS \
  -X POST "$MCP_URL" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H "mcp-session-id: $SESSION_ID" \
  --data '{
    "jsonrpc": "2.0",
    "method": "notifications/initialized"
  }' \
  >/dev/null

curl -sS \
  -X POST "$MCP_URL" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H "mcp-session-id: $SESSION_ID" \
  --data '{
    "jsonrpc": "2.0",
    "id": 2,
    "method": "tools/call",
    "params": {
      "name": "list_collections",
      "arguments": {}
    }
  }'

echo
