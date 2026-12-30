#!/usr/bin/env bash
# Start delegate-mcp: streamable-http MCP server on 127.0.0.1:<port>,
# endpoint /<MCP_SECRET>/mcp (see config.json for the port).
set -euo pipefail
cd "$(dirname "$0")"

if [ -z "${MCP_SECRET:-}" ]; then
  echo "error: MCP_SECRET is not set." >&2
  echo '  generate one with:  export MCP_SECRET="$(openssl rand -hex 16)"' >&2
  exit 1
fi

if [ ! -x .venv/bin/python ]; then
  echo "error: .venv is missing." >&2
  echo "  create it with:  python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'" >&2
  exit 1
fi

if [ ! -f config.json ]; then
  echo "error: config.json is missing next to serve.sh" >&2
  exit 1
fi

exec .venv/bin/python -m delegate_mcp.server
