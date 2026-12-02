"""Reference end-to-end MCP client for the NetBox / Obsidian stacks (stdlib only).

Exercises initialize, tools/list (only the approved read-only tools may appear), read-only tools/call
and a refused write, against one gateway base URL. Values come from the environment:

  RITSU_GATEWAY   base URL, e.g. https://<gateway-host>  or  http://<host>:<port>
  RITSU_TOKEN     bearer token of a client with allow rules for both servers
  RITSU_CAFILE    optional CA bundle for an HTTPS gateway (the certificate is verified)
  RITSU_HOST      optional Host header (when connecting by address)
Run it once per access path (LAN over HTTPS, tailnet direct, ...). Exit code 0 = all passed.
"""

from __future__ import annotations

import json
import os
import ssl
import sys
import urllib.error
import urllib.request

BASE = os.environ["RITSU_GATEWAY"].rstrip("/")
TOKEN = os.environ["RITSU_TOKEN"]
CTX = ssl.create_default_context(cafile=os.environ.get("RITSU_CAFILE") or None)
HOST = os.environ.get("RITSU_HOST")

READ_CALLS = {
    "netbox": [
        ("netbox_status", {}),
        ("list_devices", {}),
        ("search", {"query": "router"}),
        ("get_device", {"identifier": "RTX830"}),
        ("list_prefixes", {}),
    ],
    "obsidian": [
        ("index_status", {}),
        ("list_notes", {}),
        ("search_notes", {"query": "gateway"}),
        ("read_note", {"path": "05-Idea/ritsu-gateway.md"}),
    ],
}
EXPECT_TOOLS = {"netbox": 12, "obsidian": 4}
WRITE = {
    "netbox": ("create_device", {"name": "x"}),
    "obsidian": ("create_note", {"path": "05-Idea/x.md", "content": "x"}),
}


class Client:
    def __init__(self, server: str) -> None:
        self.url, self.sid, self.n = f"{BASE}/{server}/mcp", None, 0

    def rpc(self, method: str, params: dict | None = None) -> tuple[int, dict]:
        self.n += 1
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {TOKEN}",
            "Accept": "application/json, text/event-stream",
        }
        if self.sid:
            headers["Mcp-Session-Id"] = self.sid
        if HOST:
            headers["Host"] = HOST
        body = json.dumps(
            {"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}}
        )
        req = urllib.request.Request(self.url, body.encode(), headers, method="POST")
        try:
            resp = urllib.request.urlopen(req, timeout=30, context=CTX)
        except urllib.error.HTTPError as exc:
            resp = exc
        text = resp.read().decode()
        if method == "initialize" and resp.status == 200:
            self.sid = resp.headers.get("Mcp-Session-Id")
        if "data:" in text[:20]:
            text = "".join(
                ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")
            )
        return resp.status, (json.loads(text) if text.strip() else {})


def main() -> int:
    results: list[bool] = []

    def show(label: str, ok: bool, detail: str = "") -> None:
        results.append(bool(ok))
        print(f"{'PASS' if ok else 'FAIL'}  {label}  {detail}".rstrip())

    for server in ("netbox", "obsidian"):
        c = Client(server)
        s, r = c.rpc(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "ritsu-e2e", "version": "1"},
            },
        )
        show(f"{server} initialize", s == 200 and c.sid, str(r)[:60])
        s, r = c.rpc("tools/list")
        n = len(r.get("result", {}).get("tools", []))
        show(
            f"{server} tools/list shows exactly the {EXPECT_TOOLS[server]} approved tools",
            n == EXPECT_TOOLS[server],
            str(n),
        )
        for tool, args in READ_CALLS[server]:
            s, r = c.rpc("tools/call", {"name": tool, "arguments": args})
            res = r.get("result", {})
            text = (
                (res.get("content") or [{}])[0]
                .get("text", str(r))[:70]
                .replace("\n", " ")
            )
            show(
                f"{server}.{tool}",
                s == 200 and "error" not in r and not res.get("isError"),
                text,
            )
        tool, args = WRITE[server]
        s, r = c.rpc("tools/call", {"name": tool, "arguments": args})
        show(
            f"{server}.{tool} (write) refused",
            r.get("error", {}).get("data", {}).get("reason") == "unpublished",
            str(r.get("error"))[:70],
        )
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
