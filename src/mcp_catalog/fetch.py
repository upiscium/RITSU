"""Minimal MCP client for catalog retrieval (Streamable HTTP only, no deps).

Fetches ``initialize`` and ``tools/list``; ``resources/list`` and
``prompts/list`` only when the server declares those capabilities. Redirects are
never followed. Every failure carries a reason code so registration fails early
with a cause.
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

PROTOCOL_VERSION = "2025-06-18"
MAX_BODY = 4 * 1024 * 1024
MAX_PAGES = 100

UNREACHABLE = "unreachable"
TIMEOUT = "timeout"
REDIRECT = "redirect"
AUTH_REQUIRED = "auth_required"
PROTOCOL = "protocol_error"


class FetchError(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class RawCatalog:
    protocol_version: str
    server_info: dict[str, Any]
    capabilities: dict[str, Any]
    tools: list[dict[str, Any]]
    resources: list[dict[str, Any]] = field(default_factory=list)
    prompts: list[dict[str, Any]] = field(default_factory=list)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _parse_sse(body: str, request_id: int) -> dict[str, Any]:
    for block in body.replace("\r\n", "\n").split("\n\n"):
        data = "\n".join(
            line[5:].lstrip() for line in block.split("\n") if line.startswith("data:")
        )
        if not data:
            continue
        try:
            msg = json.loads(data)
        except ValueError:
            continue
        if isinstance(msg, dict) and msg.get("id") == request_id:
            return msg
    raise FetchError(PROTOCOL, "no response for request in event stream")


class McpFetcher:
    def __init__(self, timeout: float = 10.0) -> None:
        self._timeout = timeout

    def _post(
        self, url: str, payload: dict[str, Any], headers: dict[str, str]
    ) -> tuple[Any, dict[str, str]]:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                **headers,
            },
        )
        try:
            with _OPENER.open(req, timeout=self._timeout) as resp:
                raw = resp.read(MAX_BODY + 1)
                ctype = resp.headers.get("Content-Type", "")
                out_headers = {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                raise FetchError(
                    REDIRECT, f"HTTP {exc.code} (redirects are not followed)"
                ) from None
            if exc.code in (401, 403):
                raise FetchError(AUTH_REQUIRED, f"HTTP {exc.code}") from None
            raise FetchError(PROTOCOL, f"HTTP {exc.code}") from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise FetchError(TIMEOUT, "request timed out") from None
            raise FetchError(UNREACHABLE, str(exc.reason)) from None
        except TimeoutError:
            raise FetchError(TIMEOUT, "request timed out") from None
        except (OSError, ValueError) as exc:
            raise FetchError(UNREACHABLE, str(exc)) from None
        if len(raw) > MAX_BODY:
            raise FetchError(PROTOCOL, "response too large")
        if not raw.strip():
            return None, out_headers
        text = raw.decode("utf-8", errors="replace")
        if "text/event-stream" in ctype:
            return _parse_sse(text, int(payload.get("id", -1))), out_headers
        try:
            return json.loads(text), out_headers
        except ValueError:
            raise FetchError(PROTOCOL, "response is not valid JSON") from None

    def _call(
        self,
        url: str,
        headers: dict[str, str],
        rid: int,
        method: str,
        params: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, str]]:
        msg, out = self._post(
            url,
            {"jsonrpc": "2.0", "id": rid, "method": method, "params": params},
            headers,
        )
        if not isinstance(msg, dict) or msg.get("id") != rid:
            raise FetchError(PROTOCOL, f"{method}: malformed response")
        if "error" in msg:
            raise FetchError(PROTOCOL, f"{method}: server returned an error")
        result = msg.get("result")
        if not isinstance(result, dict):
            raise FetchError(PROTOCOL, f"{method}: missing result")
        return result, out

    def _list(
        self, url: str, headers: dict[str, str], rid: list[int], method: str, key: str
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            rid[0] += 1
            params = {"cursor": cursor} if cursor else {}
            result, _ = self._call(url, headers, rid[0], method, params)
            page = result.get(key)
            if not isinstance(page, list) or not all(isinstance(i, dict) for i in page):
                raise FetchError(PROTOCOL, f"{method}: invalid '{key}'")
            items.extend(page)
            cursor = result.get("nextCursor")
            if not cursor:
                return items
            if not isinstance(cursor, str):
                raise FetchError(PROTOCOL, f"{method}: invalid nextCursor")
        raise FetchError(PROTOCOL, f"{method}: too many pages")

    def fetch(self, url: str) -> RawCatalog:
        rid = [1]
        init, out = self._call(
            url,
            {},
            1,
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "ritsu-catalog", "version": "0.1.0"},
            },
        )
        version = init.get("protocolVersion")
        info = init.get("serverInfo")
        caps = init.get("capabilities")
        if (
            not isinstance(version, str)
            or not isinstance(info, dict)
            or not isinstance(caps, dict)
        ):
            raise FetchError(
                PROTOCOL, "initialize: missing protocolVersion/serverInfo/capabilities"
            )
        headers = {"MCP-Protocol-Version": version}
        if "mcp-session-id" in out:
            headers["Mcp-Session-Id"] = out["mcp-session-id"]
        self._post(
            url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, headers
        )
        tools = self._list(url, headers, rid, "tools/list", "tools")
        for tool in tools:
            if not isinstance(tool.get("name"), str) or not isinstance(
                tool.get("inputSchema"), dict
            ):
                raise FetchError(PROTOCOL, "tools/list: tool without name/inputSchema")
        resources = (
            self._list(url, headers, rid, "resources/list", "resources")
            if "resources" in caps
            else []
        )
        prompts = (
            self._list(url, headers, rid, "prompts/list", "prompts")
            if "prompts" in caps
            else []
        )
        return RawCatalog(version, info, caps, tools, resources, prompts)
