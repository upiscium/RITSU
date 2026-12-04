#!/usr/bin/env python3
"""CLI client for the RITSU MCP gateway (custom.ritsu).

One connector for every server behind RITSU. Adapted from custom.netbox; deliberate differences
(see CONNECTOR.md):

- The gateway needs a bearer token (issued by RITSU for this client). It comes from the platform's
  registered credential (nothing on disk); never printed, never on the command line.
- The server is chosen with --server; the URL path comes from the fixed SERVERS table below, never
  from user input. ALLOWED_TOOLS is per server and fail-closed (a second gate after RITSU's own
  approval and allow rules).
- Requests go through the runtime tailnet tunnel proxy (HTTPS_PROXY with the port replaced by 3130), over HTTPS.
  The proxy value embeds a runtime credential and is never printed.
- Gateway refusals are reported as such (status class / reason), so "RITSU side or upstream side"
  can be told apart.
"""

import argparse
import json
import os
import re
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PROVIDER = "custom.ritsu"
# Fixed gateway address: HTTPS (port 443) on a registered host NAME, through the shared TLS front.
# The platform credential is substituted only for a registered HTTPS host name (no IP literal, no
# plain HTTP, no other port). Fill in at install time and keep it.
GATEWAY = "https://<gateway-host-name>"
# server name -> path under the gateway (RITSU endpoint). Server names are fixed here.
SERVERS: dict[str, str] = {
    "netbox": "/netbox/mcp",
    "obsidian": "/obsidian/mcp",
}
# Initial scope is read-only. Add a name only after reading its schema and after RITSU approves it.
ALLOWED_TOOLS: dict[str, set[str]] = {
    "netbox": {
        "netbox_status",
        "list_devices",
        "get_device",
        "list_virtual_machines",
        "get_virtual_machine",
        "list_ip_addresses",
        "list_prefixes",
        "find_free_ip",
        "find_free_prefix",
        "list_services",
        "get_changelog",
        "search",
    },
    "obsidian": {"index_status", "list_notes", "read_note", "search_notes"},
}
# Credential source. Default: the platform's registered credential (nothing on disk, nothing in the
# chat). A mode-0600 file is used ONLY when RITSU_TOKEN_FILE is set explicitly (development / tests).
TOKEN_FILE = (
    Path(os.environ["RITSU_TOKEN_FILE"]) if os.environ.get("RITSU_TOKEN_FILE") else None
)
PROTOCOLS = {"2025-11-25", "2025-06-18", "2025-03-26"}
# Gateway status -> where to look (RITSU's own answers; the upstream server never produces these).
REFUSED = {
    401: "RITSU rejected the token (revoked, expired or wrong). Get a new token from the admin and "
    "replace the secret file.",
    403: "RITSU refused the request (host/origin not allowed, or plain HTTP on a path that requires "
    "HTTPS). Check the connection path.",
    404: "RITSU does not publish this server/endpoint.",
}


class McpError(RuntimeError):
    """A transport or protocol failure with no automatic replay."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise McpError("MCP endpoint redirected; verify the endpoint before continuing")


def tunnel_proxy() -> str | None:
    """Derive the tailnet tunnel proxy from the runtime proxy env (port 3130). None = direct."""
    raw = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if not raw:
        return None
    parts = urllib.parse.urlsplit(raw)
    if not parts.hostname:
        raise McpError("HTTPS_PROXY is not a usable proxy URL")
    auth = ""
    if parts.username:
        auth = parts.username
        if parts.password:
            auth += ":" + parts.password
        auth += "@"
    return f"{parts.scheme}://{auth}{parts.hostname}:3130"


def platform_bearer() -> str:
    """The Authorization header VALUE ("Bearer <surrogate>") from the platform credential helper.

    TO BE WIRED BY THE MUSE SIDE (not verified here): use the same helper the API-key connector
    template uses (dynamic_credentials.py) so that an `hsurr:` surrogate is placed in the request
    and the runtime substitutes the real token only for the registered gateway host. The real value
    must never be printed or logged.
    """
    raise McpError("credential helper is not wired yet (see CONNECTOR.md, 'Token')")


def read_token_file() -> str:
    try:
        st = TOKEN_FILE.stat()
    except OSError:
        raise McpError("token file is missing or unreadable") from None
    if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.getuid():
        raise McpError("token file must be a regular file owned by you with mode 0600")
    token = TOKEN_FILE.read_text().strip()
    if not re.fullmatch(r"ritsu_[0-9a-f]{12}_[A-Za-z0-9_-]{43}", token):
        raise McpError("token file does not hold a RITSU token")
    return "Bearer " + token


def bearer() -> str:
    return read_token_file() if TOKEN_FILE else platform_bearer()


def endpoint_for(server: str) -> str:
    if server not in SERVERS:
        raise McpError(f"unknown server (known: {', '.join(sorted(SERVERS))})")
    url = GATEWAY + SERVERS[server]
    u = urllib.parse.urlsplit(url)
    base = urllib.parse.urlsplit(GATEWAY)
    if (
        u.scheme != "https"
        or not base.hostname
        or base.hostname.startswith("<")
        or u.hostname != base.hostname
        or u.port not in (None, 443)
        or u.username
        or u.password
        or u.query
        or u.fragment
    ):
        raise McpError(
            "Endpoint must stay the fixed RITSU gateway address (is GATEWAY filled in?)"
        )
    return url


class Client:
    def __init__(self, server: str):
        self.endpoint = endpoint_for(server)
        self.auth = bearer()
        proxy = tunnel_proxy()
        handlers = [NoRedirect()]
        # HTTPS goes through the proxy with CONNECT; the certificate is verified as usual.
        handlers.insert(
            0, urllib.request.ProxyHandler({"https": proxy} if proxy else {})
        )
        self.opener = urllib.request.build_opener(*handlers)
        self.session = None
        self.protocol = "2025-11-25"
        self.sequence = 0

    def send(self, method, params, *, notification=False):
        self.sequence += 1
        request_id = None if notification else self.sequence
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            body["id"] = request_id
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self.protocol,
            "Authorization": self.auth,
        }
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(body).encode(),
            headers=headers,
            method="POST",
        )
        try:
            with self.opener.open(request, timeout=45) as response:
                if session := response.headers.get("Mcp-Session-Id"):
                    if not all(33 <= ord(c) <= 126 for c in session):
                        raise McpError("MCP server returned an invalid session header")
                    self.session = session
                if notification and response.status in (200, 202):
                    return None
                if notification:
                    raise McpError(
                        "MCP server did not accept the initialization notification"
                    )
                return self.read_result(response, request_id)
        except urllib.error.HTTPError as error:
            hint = REFUSED.get(error.code)
            if hint:
                raise McpError(f"RITSU returned HTTP {error.code}: {hint}") from None
            raise McpError(
                f"MCP returned HTTP {error.code}; the operation was not replayed"
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise McpError(
                "MCP request did not complete; check any write before retrying"
            ) from None

    @staticmethod
    def decode(payload, request_id):
        message = json.loads(payload)
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise McpError("MCP returned an invalid JSON-RPC message")
        if type(message.get("id")) is not int or message["id"] != request_id:
            return None
        if "error" in message:
            err = message["error"] if isinstance(message["error"], dict) else {}
            reason = (
                (err.get("data") or {}).get("reason")
                if isinstance(err.get("data"), dict)
                else None
            )
            if (
                err.get("code") == -32001
                and isinstance(reason, str)
                and reason.isalnum()
            ):
                raise McpError(
                    f"RITSU refused the call (reason: {reason}); the operation was not replayed"
                )
            raise McpError(
                "MCP returned a JSON-RPC error; the operation was not replayed"
            )
        if not isinstance(message.get("result"), dict):
            raise McpError("MCP returned no result object")
        return message["result"]

    @classmethod
    def read_result(cls, response, request_id):
        content_type = response.headers.get_content_type()
        if content_type == "application/json":
            result = cls.decode(response.read(), request_id)
            if result is None:
                raise McpError("MCP returned the wrong request ID")
            return result
        if content_type != "text/event-stream":
            raise McpError("MCP returned an unsupported content type")
        data = []
        while True:
            line = response.readline()
            if not line:
                raise McpError("MCP event stream ended before the matching result")
            line = line.rstrip(b"\r\n")
            if line.startswith(b"data:"):
                data.append(line[5:].lstrip(b" "))
            elif not line and data:
                result = cls.decode(b"\n".join(data), request_id)
                data.clear()
                if result is not None:
                    return result

    def initialize(self):
        result = self.send(
            "initialize",
            {
                "protocolVersion": self.protocol,
                "capabilities": {},
                "clientInfo": {"name": "muse-custom-connector", "version": "1"},
            },
        )
        protocol = result.get("protocolVersion")
        capabilities = result.get("capabilities")
        if (
            not isinstance(protocol, str)
            or protocol not in PROTOCOLS
            or not isinstance(capabilities, dict)
            or not isinstance(capabilities.get("tools"), dict)
        ):
            raise McpError("MCP server did not negotiate a supported tool protocol")
        self.protocol = protocol
        self.send("notifications/initialized", {}, notification=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("list-tools")
    listing.add_argument("--server", required=True, choices=sorted(SERVERS))
    listing.add_argument("--cursor")
    calling = sub.add_parser("call-tool")
    calling.add_argument("--server", required=True, choices=sorted(SERVERS))
    calling.add_argument("--name", required=True)
    calling.add_argument("--arguments-file", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "call-tool":
        if args.name not in ALLOWED_TOOLS[args.server]:
            parser.error(
                "Inspect this operation's schema and add its exact name to ALLOWED_TOOLS for this server"
            )
        arguments = json.loads(args.arguments_file.read_bytes())
        if not isinstance(arguments, dict):
            parser.error("arguments must be a JSON object")
    client = Client(args.server)
    client.initialize()
    if args.command == "list-tools":
        result = client.send(
            "tools/list", {"cursor": args.cursor} if args.cursor else {}
        )
    else:
        result = client.send("tools/call", {"name": args.name, "arguments": arguments})
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result.get("isError") else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (McpError, ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1)
