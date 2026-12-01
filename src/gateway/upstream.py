"""Upstream access: no redirects, per-upstream timeouts and concurrency caps."""

from __future__ import annotations

import http.client
import json
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

MAX_UPSTREAM_BODY = 16 * 1024 * 1024


class UpstreamError(Exception):
    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind  # unreachable | timeout | redirect | protocol


@dataclass
class Health:
    in_flight: int = 0
    last_ok: float | None = None
    last_error: float | None = None
    last_error_kind: str | None = None
    consecutive_failures: int = 0


class Upstreams:
    """Concurrency cap + health bookkeeping, one slot pool per server."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._lock = threading.Lock()
        self._health: dict[str, Health] = {}

    def acquire(self, server: str) -> bool:
        with self._lock:
            h = self._health.setdefault(server, Health())
            if h.in_flight >= self._limit:
                return False
            h.in_flight += 1
            return True

    def release(self, server: str) -> None:
        with self._lock:
            self._health[server].in_flight -= 1

    def record(self, server: str, ok: bool, kind: str | None = None) -> None:
        with self._lock:
            h = self._health.setdefault(server, Health())
            if ok:
                h.last_ok, h.consecutive_failures = time.time(), 0
            else:
                h.last_error, h.last_error_kind = time.time(), kind
                h.consecutive_failures += 1

    def status(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {
                s: {
                    "in_flight": h.in_flight,
                    "last_ok": h.last_ok,
                    "last_error": h.last_error,
                    "last_error_kind": h.last_error_kind,
                    "consecutive_failures": h.consecutive_failures,
                }
                for s, h in self._health.items()
            }


@dataclass
class UpstreamResponse:
    conn: http.client.HTTPConnection
    resp: http.client.HTTPResponse
    status: int
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def is_sse(self) -> bool:
        return "text/event-stream" in self.headers.get("content-type", "")

    def close(self) -> None:
        self.conn.close()

    def read_json(self) -> Any:
        body = self.resp.read(MAX_UPSTREAM_BODY + 1)
        if len(body) > MAX_UPSTREAM_BODY:
            raise UpstreamError("protocol", "response too large")
        if not body.strip():
            return None
        try:
            return json.loads(body)
        except ValueError:
            raise UpstreamError("protocol", "invalid JSON") from None

    def sse_events(self) -> Iterator[list[bytes]]:
        """Yield events as lists of raw lines (without the terminating blank line)."""
        lines: list[bytes] = []
        while True:
            try:
                raw = self.resp.readline(MAX_UPSTREAM_BODY)
            except (OSError, http.client.HTTPException) as exc:
                raise UpstreamError("unreachable", str(exc)) from None
            if not raw:
                if lines:
                    yield lines
                return
            line = raw.rstrip(b"\r\n")
            if line:
                lines.append(line)
            elif lines:
                yield lines
                lines = []

    def first_message(self, request_id: Any) -> Any:
        """Return the JSON-RPC message answering ``request_id`` (JSON or SSE)."""
        if not self.is_sse:
            return self.read_json()
        for event in self.sse_events():
            data = b"\n".join(
                ln[5:].lstrip() for ln in event if ln.startswith(b"data:")
            )
            try:
                msg = json.loads(data)
            except ValueError:
                continue
            if (
                isinstance(msg, dict)
                and msg.get("id") == request_id
                and "method" not in msg
            ):
                return msg
        raise UpstreamError("protocol", "no response in event stream")


def open_upstream(
    method: str,
    url: str,
    body: bytes | None,
    headers: dict[str, str],
    connect_timeout: float,
    read_timeout: float,
) -> UpstreamResponse:
    parts = urlsplit(url)
    cls = (
        http.client.HTTPSConnection
        if parts.scheme == "https"
        else http.client.HTTPConnection
    )
    conn = cls(parts.hostname or "", parts.port, timeout=connect_timeout)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    try:
        conn.connect()
        if conn.sock is not None:
            conn.sock.settimeout(read_timeout)
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
    except TimeoutError:
        conn.close()
        raise UpstreamError("timeout") from None
    except (OSError, http.client.HTTPException) as exc:
        conn.close()
        raise UpstreamError("unreachable", type(exc).__name__) from None
    if 300 <= resp.status < 400:
        conn.close()
        raise UpstreamError(
            "redirect", f"HTTP {resp.status} (redirects are not followed)"
        )
    return UpstreamResponse(
        conn, resp, resp.status, {k.lower(): v for k, v in resp.getheaders()}
    )
