"""Gateway HTTP server (stdlib only).

Order of checks for every request (fail closed): Host -> Origin -> token ->
route (404 for anything not registered) -> JSON-RPC inspection / authorization
-> upstream relay -> access log. Only tools are supported in v1.
"""

from __future__ import annotations

import ipaddress
import json
import re
import secrets
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from src.client_auth.service import Actor, AuthService
from src.diag import log_internal_error
from src.mcp_catalog.labels import IDENTITY_HEADER
from src.mcp_catalog.snapshot import CatalogSnapshot
from src.netutil import effective_client, in_networks

from .accesslog import AccessLog, AccessLogError
from .config import RESERVED_NAMES, GatewayConfig
from .sessions import SessionTable
from .upstream import UpstreamError, UpstreamResponse, Upstreams, open_upstream

# What the gateway guarantees to an upstream that opted in: the authenticated client_id, as this header.
# Built here from scratch; nothing the client sent under X-Ritsu-* is ever forwarded.
IDENTITY_HEADER_NAME = "X-Ritsu-Client"
_IDENTITY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
ERR_FORBIDDEN = -32001
ERR_BUSY = -32002
ERR_UPSTREAM = -32003
ERR_METHOD = -32601
ERR_PARAMS = -32602
ERR_PARSE = -32700
ERR_INVALID = -32600
FORWARDED_NOTIFICATIONS = frozenset(
    {"notifications/initialized", "notifications/cancelled"}
)


@dataclass(frozen=True)
class ServerInfo:
    name: str
    endpoint: str
    upstream: str
    snapshot: CatalogSnapshot | None
    identity: str | None = None  # "header": the upstream opted in to X-Ritsu-Client


class Resolver(Protocol):
    def resolve(self, server: str) -> ServerInfo | None: ...


class StateResolver:
    """Registered servers from the registry state. Until the discovery adapter
    (#24) exists, the upstream URL is the ``source`` recorded in the snapshot and
    the public endpoint is that URL's path."""

    def __init__(self, state_dir: Path) -> None:
        self._dir = state_dir

    def _load(self, name: str) -> Any:
        p = self._dir / name
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

    def resolve(self, server: str) -> ServerInfo | None:
        if server not in self._load("registrations.json"):
            return None
        raw = self._load("catalog.json").get(server)
        if not raw:
            return None
        snap = CatalogSnapshot.from_dict(raw)
        # Declared endpoint (compose label); older catalogs fall back to the upstream path.
        endpoint = snap.endpoint
        if endpoint is None:
            endpoint = urlsplit(snap.source).path.strip("/")
        return ServerInfo(server, endpoint, snap.source, snap, snap.identity)


@dataclass
class Ctx:
    request_id: str
    start: float
    client_id: str | None = None
    token_id: str | None = None
    server: str | None = None
    method: str | None = None
    tool: str | None = None
    status: int | None = None
    # Who is on the other end, as seen through the trusted proxies (the TCP peer otherwise).
    source_ip: str | None = None
    https: bool | None = None
    # True when the authenticated client_id was sent to the upstream (declared by the upstream).
    identity: bool | None = None


class Gateway:
    def __init__(
        self,
        config: GatewayConfig,
        auth: AuthService,
        resolver: Resolver,
        accesslog: AccessLog | None = None,
    ) -> None:
        self.config = config
        self.auth = auth
        self.resolver = resolver
        self.accesslog = accesslog or AccessLog(
            config.access_log_dir, config.retention_days
        )
        self.upstreams = Upstreams(config.upstream_limit)
        self.sessions = SessionTable(
            config.session_idle, config.session_max, config.session_max_per_client
        )

    def log(self, ctx: Ctx, outcome: str, phase: str = "final") -> None:
        rec: dict[str, Any] = {
            "request_id": ctx.request_id,
            "phase": phase,
            "client_id": ctx.client_id,
            "token_id": ctx.token_id,
            "server": ctx.server,
            "method": ctx.method,
            "tool": ctx.tool,
            "source_ip": ctx.source_ip,
            "https": ctx.https,
            "identity": ctx.identity,
            "outcome": outcome,
            "http_status": ctx.status,
            "duration_ms": int((time.monotonic() - ctx.start) * 1000),
        }
        self.accesslog.write({k: v for k, v in rec.items() if v is not None})

    def safe_log(self, ctx: Ctx, outcome: str) -> None:
        # Used where nothing is forwarded: a failed write cannot weaken anything.
        try:
            self.log(ctx, outcome)
        except AccessLogError:
            pass

    def make_server(self) -> ThreadingHTTPServer:
        gw = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "ritsu-gateway"

            def log_message(self, *args: Any) -> None:
                pass

            # ---- helpers -------------------------------------------------
            def _reply(
                self,
                ctx: Ctx,
                status: int,
                obj: Any = None,
                headers: dict[str, str] | None = None,
            ) -> None:
                ctx.status = status
                body = b"" if obj is None else json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                if obj is not None:
                    self.send_header("Content-Type", "application/json")
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def _error(
                self,
                ctx: Ctx,
                status: int,
                rid: Any,
                code: int,
                message: str,
                reason: str | None = None,
                headers: dict[str, str] | None = None,
            ) -> None:
                err: dict[str, Any] = {"code": code, "message": message}
                if reason:
                    err["data"] = {"reason": reason}
                self._reply(
                    ctx, status, {"jsonrpc": "2.0", "id": rid, "error": err}, headers
                )

            def _result(
                self, ctx: Ctx, rid: Any, result: Any, headers: Any = None
            ) -> None:
                self._reply(
                    ctx, 200, {"jsonrpc": "2.0", "id": rid, "result": result}, headers
                )

            def _up_headers(self, upstream_sid: str | None) -> dict[str, str]:
                h = {
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                }
                pv = self.headers.get("MCP-Protocol-Version")
                if pv:
                    h["MCP-Protocol-Version"] = pv
                if upstream_sid:
                    h["Mcp-Session-Id"] = upstream_sid
                return h  # never the client's Authorization

            # ---- entry points --------------------------------------------
            def do_POST(self) -> None:
                self._handle("POST")

            def do_GET(self) -> None:
                self._handle("GET")

            def do_DELETE(self) -> None:
                self._handle("DELETE")

            do_PUT = do_PATCH = do_OPTIONS = do_HEAD = do_GET

            def _handle(self, verb: str) -> None:
                if self.command not in ("GET", "POST", "DELETE"):
                    verb = self.command
                ctx = Ctx(secrets.token_hex(8), time.monotonic())
                try:
                    self._identify(ctx)
                    self._route(verb, ctx)
                except (BrokenPipeError, ConnectionResetError):
                    return
                except Exception as exc:  # noqa: BLE001  last resort: deny, never leak internals
                    log_internal_error("gateway", exc)
                    if ctx.status is None:
                        self._error(ctx, 500, None, -32603, "internal error")
                    gw.safe_log(ctx, "internal_error")

            def _identify(self, ctx: Ctx) -> None:
                """Record the effective client address first, so that even refused requests are
                attributable. X-Forwarded-* count only from trusted proxies (forgeries are ignored)."""
                try:
                    addr, https = effective_client(
                        self.client_address[0],
                        self.headers.get("X-Forwarded-For", ""),
                        self.headers.get("X-Forwarded-Proto", ""),
                        gw.config.trusted_proxies,
                    )
                    ctx.source_ip, ctx.https = str(addr), https
                except ValueError:
                    ctx.source_ip, ctx.https = str(self.client_address[0]), False

            def _route(self, verb: str, ctx: Ctx) -> None:
                cfg = gw.config
                host = (self.headers.get("Host") or "").lower()
                if (
                    host not in cfg.allowed_hosts
                    and host.split(":")[0] not in cfg.allowed_hosts
                ):
                    self._reply(ctx, 421)
                    return gw.safe_log(ctx, "host_rejected")
                origin = self.headers.get("Origin")
                if origin is not None and origin.lower() not in cfg.allowed_origins:
                    self._reply(ctx, 403)
                    return gw.safe_log(ctx, "origin_rejected")
                ip = ipaddress.ip_address(ctx.source_ip or self.client_address[0])
                if in_networks(ip, cfg.https_required_cidrs) and not ctx.https:
                    # e.g. the LAN: bearer tokens must not cross it in clear text
                    self._reply(ctx, 403)
                    return gw.safe_log(ctx, "https_required")
                path = urlsplit(self.path).path
                if verb == "GET" and path == "/healthz":
                    return self._reply(ctx, 200, {"status": "ok"})
                actor = self._authenticate()
                if actor is None:
                    self._reply(ctx, 401, headers={"WWW-Authenticate": "Bearer"})
                    return gw.safe_log(ctx, "unauthenticated")
                ctx.client_id, ctx.token_id = actor.client_id, actor.token_id
                parts = path.strip("/").split("/", 1)
                info = (
                    None
                    if parts[0] in RESERVED_NAMES
                    else gw.resolver.resolve(parts[0])
                )
                if (
                    info is None
                    or (parts[1] if len(parts) > 1 else "").strip("/") != info.endpoint
                ):
                    self._reply(ctx, 404)
                    return gw.safe_log(ctx, "not_found")
                ctx.server = info.name
                if verb == "POST":
                    self._post(ctx, actor, info)
                elif verb == "DELETE":
                    self._delete(ctx, actor, info)
                else:
                    ctx.method = verb
                    self._reply(ctx, 405, headers={"Allow": "POST, DELETE"})
                    gw.safe_log(ctx, "method_not_allowed")

            def _authenticate(self) -> Actor | None:
                value = self.headers.get("Authorization") or ""
                scheme, _, token = value.partition(" ")
                if scheme.lower() != "bearer" or not token:
                    return None
                return gw.auth.authenticate(token.strip())

            # ---- POST ----------------------------------------------------
            def _post(self, ctx: Ctx, actor: Actor, info: ServerInfo) -> None:
                if self.headers.get("Transfer-Encoding"):
                    self._error(ctx, 411, None, ERR_INVALID, "Content-Length required")
                    return gw.safe_log(ctx, "bad_request")
                try:
                    length = int(self.headers.get("Content-Length", ""))
                except ValueError:
                    self._error(ctx, 411, None, ERR_INVALID, "Content-Length required")
                    return gw.safe_log(ctx, "bad_request")
                if length < 0 or length > gw.config.max_body:
                    self._error(ctx, 413, None, ERR_INVALID, "request too large")
                    return gw.safe_log(ctx, "too_large")
                try:
                    msg = json.loads(self.rfile.read(length))
                except ValueError:
                    self._error(ctx, 400, None, ERR_PARSE, "invalid JSON")
                    return gw.safe_log(ctx, "bad_request")
                if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
                    # batches and client-side JSON-RPC responses are not supported
                    self._error(ctx, 400, None, ERR_INVALID, "unsupported message")
                    return gw.safe_log(ctx, "bad_request")
                method: str = msg["method"]
                ctx.method = method
                rid = msg.get("id")
                is_request = "id" in msg
                if method == "initialize":
                    return self._initialize(ctx, actor, info, msg)
                sid = self.headers.get("Mcp-Session-Id")
                if not sid:
                    self._error(ctx, 400, rid, ERR_INVALID, "Mcp-Session-Id required")
                    return gw.safe_log(ctx, "no_session")
                session = gw.sessions.get(sid, actor.client_id, info.name)
                if session is None:
                    self._error(ctx, 404, rid, ERR_INVALID, "unknown session")
                    return gw.safe_log(ctx, "unknown_session")
                if not is_request:
                    if method in FORWARDED_NOTIFICATIONS:
                        return self._forward_notification(
                            ctx, info, msg, session.upstream_sid
                        )
                    self._reply(ctx, 202)
                    return gw.safe_log(ctx, "ignored")
                if method == "ping":
                    self._result(ctx, rid, {})
                    return gw.safe_log(ctx, "ok")
                if method == "tools/list":
                    tools = gw.auth.visible_tools(actor, info.name, info.snapshot)
                    out = []
                    for t in tools:
                        entry: dict[str, Any] = {
                            "name": t.name,
                            "description": t.description,
                            "inputSchema": t.input_schema,
                        }
                        if t.title is not None:
                            entry["title"] = t.title
                        if t.output_schema is not None:
                            entry["outputSchema"] = t.output_schema
                        if t.annotations:
                            entry["annotations"] = t.annotations
                        out.append(entry)
                    self._result(ctx, rid, {"tools": out})
                    return gw.safe_log(ctx, "ok")
                if method == "tools/call":
                    return self._tools_call(
                        ctx, actor, info, msg, session.upstream_sid, sid
                    )
                self._error(ctx, 200, rid, ERR_METHOD, "method not supported")
                gw.safe_log(ctx, "method_not_supported")

            def _tools_call(
                self,
                ctx: Ctx,
                actor: Actor,
                info: ServerInfo,
                msg: dict[str, Any],
                upstream_sid: str | None,
                sid: str,
            ) -> None:
                rid = msg.get("id")
                params = msg.get("params")
                name = params.get("name") if isinstance(params, dict) else None
                if not isinstance(name, str):
                    self._error(ctx, 200, rid, ERR_PARAMS, "invalid params")
                    return gw.safe_log(ctx, "bad_request")
                ctx.tool = name
                decision = gw.auth.authorize(actor, info.name, name, info.snapshot)
                if not decision.allow:
                    self._error(
                        ctx,
                        200,
                        rid,
                        ERR_FORBIDDEN,
                        "tool not permitted",
                        decision.reason,
                    )
                    return gw.safe_log(ctx, decision.reason)

                def consume(up: UpstreamResponse) -> None:
                    if up.status == 404:
                        gw.sessions.delete(sid)
                        self._error(ctx, 404, rid, ERR_INVALID, "session expired")
                        return
                    if up.status >= 400:
                        raise UpstreamError("protocol", f"HTTP {up.status}")
                    if up.is_sse:
                        self._relay_sse(ctx, up)
                    else:
                        self._reply(ctx, 200, up.read_json())

                # Forward exactly what was authorized (re-serialized, not raw bytes).
                self._upstream(
                    ctx,
                    info,
                    rid,
                    "POST",
                    json.dumps(msg).encode(),
                    upstream_sid,
                    consume,
                )

            def _forward_notification(
                self,
                ctx: Ctx,
                info: ServerInfo,
                msg: dict[str, Any],
                upstream_sid: str | None,
            ) -> None:
                def consume(up: UpstreamResponse) -> None:
                    self._reply(ctx, 202)

                self._upstream(
                    ctx,
                    info,
                    None,
                    "POST",
                    json.dumps(msg).encode(),
                    upstream_sid,
                    consume,
                )

            def _initialize(
                self, ctx: Ctx, actor: Actor, info: ServerInfo, msg: dict[str, Any]
            ) -> None:
                rid = msg.get("id")

                def consume(up: UpstreamResponse) -> None:
                    if up.status >= 400:
                        raise UpstreamError("protocol", f"HTTP {up.status}")
                    answer = up.first_message(rid)
                    result = answer.get("result") if isinstance(answer, dict) else None
                    if not isinstance(result, dict) or "protocolVersion" not in result:
                        raise UpstreamError("protocol", "bad initialize result")
                    caps = result.get("capabilities")
                    tools_cap = caps.get("tools", {}) if isinstance(caps, dict) else {}
                    # Only tools are exposed; upstream "instructions" are untrusted text and dropped.
                    safe = {
                        "protocolVersion": result["protocolVersion"],
                        "serverInfo": result.get("serverInfo", {}),
                        "capabilities": {"tools": tools_cap},
                    }
                    sid = gw.sessions.create(
                        actor.client_id, info.name, up.headers.get("mcp-session-id")
                    )
                    self._result(ctx, rid, safe, {"Mcp-Session-Id": sid})

                self._upstream(
                    ctx, info, rid, "POST", json.dumps(msg).encode(), None, consume
                )

            # ---- DELETE --------------------------------------------------
            def _delete(self, ctx: Ctx, actor: Actor, info: ServerInfo) -> None:
                ctx.method = "DELETE"
                sid = self.headers.get("Mcp-Session-Id") or ""
                session = gw.sessions.get(sid, actor.client_id, info.name)
                if session is None:
                    self._reply(ctx, 404)
                    return gw.safe_log(ctx, "unknown_session")
                gw.sessions.delete(sid)
                if session.upstream_sid is None:
                    self._reply(ctx, 204)
                    return gw.safe_log(ctx, "ok")

                def consume(up: UpstreamResponse) -> None:
                    self._reply(ctx, 204)

                self._upstream(
                    ctx, info, None, "DELETE", None, session.upstream_sid, consume
                )

            # ---- relay ---------------------------------------------------
            def _relay_sse(self, ctx: Ctx, up: UpstreamResponse) -> None:
                ctx.status = 200
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                for event in up.sse_events():
                    data = b"\n".join(
                        ln[5:].lstrip() for ln in event if ln.startswith(b"data:")
                    )
                    if data:
                        try:
                            m = json.loads(data)
                        except ValueError:
                            continue  # not valid JSON-RPC: drop
                        if isinstance(m, dict) and "method" in m and "id" in m:
                            continue  # server-initiated request: unsupported, dropped
                    self.wfile.write(b"\n".join(event) + b"\n\n")
                    self.wfile.flush()

            def _upstream(
                self,
                ctx: Ctx,
                info: ServerInfo,
                rid: Any,
                method: str,
                body: bytes | None,
                upstream_sid: str | None,
                consume: Any,
            ) -> None:
                headers = self._up_headers(upstream_sid)
                ctx.identity = False
                if info.identity == IDENTITY_HEADER:
                    # The upstream declared that it wants to know who calls. Only the
                    # client_id (never the token or its id), and only a well-formed one.
                    if not _IDENTITY_RE.fullmatch(ctx.client_id or ""):
                        self._error(
                            ctx, 403, rid, ERR_FORBIDDEN, "identity not allowed"
                        )
                        return gw.safe_log(ctx, "identity_rejected")
                    headers[IDENTITY_HEADER_NAME] = str(ctx.client_id)
                    ctx.identity = True
                # Record the decision BEFORE anything is forwarded; if the audit
                # log cannot be written, nothing is forwarded (fail closed).
                try:
                    gw.log(ctx, "forwarded", phase="decision")
                except AccessLogError:
                    self._error(ctx, 503, rid, ERR_UPSTREAM, "audit log unavailable")
                    return
                if not gw.upstreams.acquire(info.name):
                    self._error(ctx, 503, rid, ERR_BUSY, "upstream busy")
                    return gw.safe_log(ctx, "rate_limited")
                outcome = "ok"
                try:
                    up = open_upstream(
                        method,
                        info.upstream,
                        body,
                        headers,
                        gw.config.connect_timeout,
                        gw.config.read_timeout,
                    )
                    try:
                        consume(up)
                        gw.upstreams.record(info.name, True)
                    finally:
                        up.close()
                except UpstreamError as exc:
                    gw.upstreams.record(info.name, False, exc.kind)
                    outcome = f"upstream_{exc.kind}"
                    if ctx.status is None:
                        status = 504 if exc.kind == "timeout" else 502
                        self._error(
                            ctx, status, rid, ERR_UPSTREAM, "upstream error", exc.kind
                        )
                finally:
                    gw.upstreams.release(info.name)
                gw.safe_log(ctx, outcome)

        srv = ThreadingHTTPServer((self.config.bind, self.config.port), Handler)
        srv.daemon_threads = True
        return srv
