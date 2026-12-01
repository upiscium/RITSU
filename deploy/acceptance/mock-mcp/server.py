"""A tiny MCP server (Streamable HTTP, stateless, tools only) for acceptance tests.

It stands in for NetBox/Obsidian MCP so the whole chain can be exercised on the
dedicated VM without touching real systems. Behaviour is driven by environment
variables, which the acceptance procedure changes through the admin web's .env editor:

  MOCK_TOOLS_VERSION  1 (default): tools echo, read_value, write_value
                      2: adds the tool `extra_tool` and changes the echo description
  MOCK_HEALTH         ok (default) | fail  -> GET /health returns 200 | 500
  MOCK_PORT           listen port (default 8000)
"""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

PROTOCOL_VERSION = "2025-06-18"


def tools() -> list[dict[str, Any]]:
    v2 = os.environ.get("MOCK_TOOLS_VERSION", "1") == "2"
    obj = {"type": "object", "properties": {"text": {"type": "string"}}}
    listing = [
        {
            "name": "echo",
            "description": "Echo the text back" + (" (v2: now louder)" if v2 else ""),
            "inputSchema": obj,
            "annotations": {"readOnlyHint": True},
        },
        {
            "name": "read_value",
            "description": "Read a value (declared read-only)",
            "inputSchema": {"type": "object"},
            "annotations": {"readOnlyHint": True},
        },
        # No annotations on purpose: it must be treated as a write.
        {"name": "write_value", "description": "Write a value", "inputSchema": obj},
    ]
    if v2:
        listing.append({"name": "extra_tool", "description": "Added in v2", "inputSchema": {"type": "object"}})
    return listing


def handle(msg: dict[str, Any]) -> dict[str, Any] | None:
    method, rid = msg.get("method"), msg.get("id")
    if "id" not in msg:
        return None  # notification
    if method == "initialize":
        result: Any = {
            "protocolVersion": PROTOCOL_VERSION,
            "serverInfo": {"name": "mock-mcp", "version": os.environ.get("MOCK_TOOLS_VERSION", "1")},
            "capabilities": {"tools": {}},
        }
    elif method == "tools/list":
        result = {"tools": tools()}
    elif method == "tools/call":
        params = msg.get("params") or {}
        text = (params.get("arguments") or {}).get("text", "")
        result = {"content": [{"type": "text", "text": f"{params.get('name')}: {text}"}]}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        if self.path == "/health":
            ok = os.environ.get("MOCK_HEALTH", "ok") == "ok"
            self.send_response(200 if ok else 500)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok" if ok else b"no")
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_POST(self) -> None:
        if self.path != "/mcp":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        msg = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        reply = handle(msg)
        if reply is None:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def make_server(port: int) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(("0.0.0.0", port), Handler)  # noqa: S104  inside the container


if __name__ == "__main__":
    make_server(int(os.environ.get("MOCK_PORT", "8000"))).serve_forever()
