"""Admin web server: network gate -> Host -> HTTPS rule -> session -> CSRF.

Server-rendered HTML, no JavaScript. Screens are added in the next PR; this one
provides authentication, sessions, CSRF protection, throttling and the network
rules (multiple bind addresses, source allow-list, HTTPS required for ranges such
as the LAN).
"""

from __future__ import annotations

import hmac
import html
import secrets
import time
from collections.abc import Callable
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from src.admin.audit import AuditError
from src.diag import log_internal_error
from src.netutil import effective_client

from .assets import STACKS_JS
from .auth import CredentialStore, SessionStore, Throttle
from .catalog_ui import CatalogUI
from .config import Address, Network, WebConfig
from .stacks_ui import StacksUI
from .theme import BASE_CSS

COOKIE = "ritsu_admin_session"
LOGIN_CSRF_COOKIE = "ritsu_admin_login"
MAX_FORM = 4096
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
}


def _in(addr: Address, nets: tuple[Network, ...]) -> bool:
    return any(addr in n for n in nets)


_NAV = (
    ("stacks", "/stacks", "Stacks"),
    ("catalog", "/catalog", "Catalog"),
    ("clients", "/clients", "Clients"),
    ("status", "/status", "Status"),
)


def _header(active: str, csrf: str, shown: frozenset[str]) -> str:
    links = "".join(
        f"<a href='{href}'{' aria-current=page' if key == active else ''}>{label}</a>"
        for key, href, label in _NAV
        if key in shown
    )
    return (
        "<header class=top><a class=brand href='/'>RITSU Console</a>"
        f"<nav>{links}</nav>"
        "<form method=post action=/logout>"
        f"<input type=hidden name=csrf value='{html.escape(csrf)}'>"
        "<button>Sign out</button></form></header>"
    )


def _page(title: str, body: str, nav: str = "") -> bytes:
    return (
        "<!doctype html><html><head><meta charset=utf-8>"
        f"<title>{html.escape(title)}</title>{BASE_CSS}</head>"
        f"<body>{nav}<div class=wrap>{body}</div></body></html>"
    ).encode()


class AdminWeb:
    def __init__(
        self,
        config: WebConfig,
        creds: CredentialStore,
        audit: Callable[[dict[str, Any]], None],
        stacks: Callable[[], list[str]] = list,
        clock: Callable[[], float] = time.time,
        ui: StacksUI | None = None,
        catalog_ui: CatalogUI | None = None,
    ) -> None:
        self.ui = ui
        self.catalog_ui = catalog_ui
        self.config = config
        self.creds = creds
        self.audit = audit
        self.stacks = stacks
        self.sessions = SessionStore(
            clock, config.session_idle, config.session_absolute
        )
        self.throttle = Throttle(clock, config.max_failures, config.failure_window)

    def make_servers(self) -> list[ThreadingHTTPServer]:
        servers = []
        for host, port in self.config.binds:
            srv = ThreadingHTTPServer((host, port), self._handler())
            srv.daemon_threads = True
            servers.append(srv)
        return servers

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        app = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "ritsu-admin"

            def log_message(self, *args: Any) -> None:
                pass

            # ---- response helpers ---------------------------------------
            def _send(
                self,
                status: int,
                body: bytes = b"",
                headers: dict[str, str] | None = None,
                cookies: list[str] | None = None,
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                if body and "Content-Type" not in (headers or {}):
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                for k, v in {**SECURITY_HEADERS, **(headers or {})}.items():
                    self.send_header(k, v)
                for c in cookies or []:
                    self.send_header("Set-Cookie", c)
                self.end_headers()
                if body and self.command != "HEAD":
                    self.wfile.write(body)

            def _redirect(self, where: str, cookies: list[str] | None = None) -> None:
                self._send(303, headers={"Location": where}, cookies=cookies)

            def _cookie(self, name: str) -> str:
                jar: SimpleCookie = SimpleCookie()
                try:
                    jar.load(self.headers.get("Cookie", ""))
                except Exception:  # noqa: BLE001  malformed cookie header = no cookie
                    return ""
                return jar[name].value if name in jar else ""

            def _set_cookie(
                self, name: str, value: str, secure: bool, max_age: int
            ) -> str:
                attrs = f"{name}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"
                return attrs + ("; Secure" if secure else "")

            def _form(
                self, max_bytes: int = MAX_FORM, max_fields: int = 10
            ) -> dict[str, str] | None:
                try:
                    n = int(self.headers.get("Content-Length", ""))
                except ValueError:
                    return None
                if not 0 <= n <= max_bytes:
                    return None
                data = parse_qs(
                    self.rfile.read(n).decode("utf-8", "replace"),
                    max_num_fields=max_fields,
                )
                return {k: v[0] for k, v in data.items()}

            def _audit(self, **fields: Any) -> bool:
                try:
                    app.audit(fields)
                    return True
                except AuditError:
                    return False

            # ---- network gate -------------------------------------------
            def _peer(self) -> tuple[Address, bool]:
                """(effective client address, arrived over HTTPS). Forwarding headers
                are honoured only from trusted proxies."""
                return effective_client(
                    self.client_address[0],
                    self.headers.get("X-Forwarded-For", ""),
                    self.headers.get("X-Forwarded-Proto", ""),
                    app.config.trusted_proxies,
                )

            def _gate(self) -> tuple[str, bool] | None:
                cfg = app.config
                ip, https = self._peer()
                if not _in(ip, cfg.allowed_cidrs):
                    self._send(403, _page("Forbidden", "<p>forbidden</p>"))
                    self._audit(
                        event="request_denied", reason="source", source_ip=str(ip)
                    )
                    return None
                host = (self.headers.get("Host") or "").lower()
                if (
                    host not in cfg.allowed_hosts
                    and host.rsplit(":", 1)[0] not in cfg.allowed_hosts
                ):
                    self._send(421)
                    self._audit(
                        event="request_denied", reason="host", source_ip=str(ip)
                    )
                    return None
                if _in(ip, cfg.https_required_cidrs) and not https:
                    self._send(403, _page("HTTPS required", "<p>HTTPS is required</p>"))
                    self._audit(
                        event="request_denied",
                        reason="https_required",
                        source_ip=str(ip),
                    )
                    return None
                return str(ip), https

            # ---- routing ------------------------------------------------
            def do_GET(self) -> None:
                self._handle()

            def do_POST(self) -> None:
                self._handle()

            do_HEAD = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_GET

            def _handle(self) -> None:
                try:
                    gate = self._gate()
                    if gate is None:
                        return
                    self._dispatch(*gate)
                except (BrokenPipeError, ConnectionResetError):
                    return
                except Exception as exc:  # noqa: BLE001  last resort: never leak internals
                    log_internal_error("admin", exc)
                    self._send(500, _page("Error", "<p>internal error</p>"))

            def _session(self, ip: str) -> tuple[str, Any] | None:
                sid = self._cookie(COOKIE)
                s = app.sessions.get(sid, ip) if sid else None
                return (sid, s) if s is not None else None

            def _dispatch(self, ip: str, https: bool) -> None:
                path = urlsplit(self.path).path
                if self.command not in ("GET", "POST"):
                    return self._send(405, headers={"Allow": "GET, POST"})
                if path == "/healthz" and self.command == "GET":
                    return self._send(200, _page("ok", "<p>ok</p>"))
                if path == "/login":
                    return (
                        self._login_form(ip, https)
                        if self.command == "GET"
                        else self._login(ip, https)
                    )
                if path == "/logout" and self.command == "POST":
                    return self._logout(ip, https)
                if path == "/" and self.command == "GET":
                    return self._index(ip)
                if path == "/assets/stacks.js" and self.command == "GET":
                    return self._asset(ip)
                if path == "/stacks" or path.startswith("/stacks/"):
                    return self._stacks_ui(path, ip)
                if path in ("/catalog", "/clients", "/status") or path.startswith(
                    ("/catalog/", "/clients/")
                ):
                    return self._stacks_ui(path, ip)
                self._send(404, _page("Not found", "<p>not found</p>"))

            # ---- pages --------------------------------------------------
            def _login_form(self, ip: str, https: bool) -> None:
                token = secrets.token_urlsafe(24)
                body = (
                    "<div class=center><form class='panel login' method=post action=/login>"
                    "<div class=brand-title>RITSU Console</div>"
                    f"<input type=hidden name=csrf value='{token}'>"
                    "<label>User<input name=user autocomplete=username autofocus></label>"
                    "<label>Password<input type=password name=password "
                    "autocomplete=current-password></label>"
                    "<button class=primary>Sign in</button></form></div>"
                )
                self._send(
                    200,
                    _page("Sign in", body),
                    cookies=[self._set_cookie(LOGIN_CSRF_COOKIE, token, https, 600)],
                )

            def _login(self, ip: str, https: bool) -> None:
                form = self._form()
                token = self._cookie(LOGIN_CSRF_COOKIE)
                if (
                    form is None
                    or not token
                    or not hmac.compare_digest(form.get("csrf", ""), token)
                ):
                    return self._send(400, _page("Bad request", "<p>invalid form</p>"))
                user, password = form.get("user", ""), form.get("password", "")
                keys = [Throttle.key("ip", ip), Throttle.key("user", user.lower())]
                wait = app.throttle.retry_after(keys)
                if wait:
                    self._audit(event="login_throttled", source_ip=ip)
                    return self._send(
                        429,
                        _page("Too many attempts", "<p>try again later</p>"),
                        headers={"Retry-After": str(wait)},
                    )
                if not app.creds.verify(user, password):
                    app.throttle.failure(keys)
                    self._audit(
                        event="login_failure", source_ip=ip
                    )  # no attempted user name
                    return self._send(
                        401, _page("Sign in failed", "<p>invalid credentials</p>")
                    )
                if not self._audit(event="login_success", user=user, source_ip=ip):
                    return self._send(
                        503, _page("Unavailable", "<p>audit log unavailable</p>")
                    )
                app.throttle.success(keys)
                sid, _ = app.sessions.create(user, ip)
                self._redirect(
                    "/",
                    [
                        self._set_cookie(
                            COOKIE, sid, https, int(app.config.session_absolute)
                        ),
                        self._set_cookie(LOGIN_CSRF_COOKIE, "", https, 0),
                    ],
                )

            def _logout(self, ip: str, https: bool) -> None:
                found = self._session(ip)
                form = self._form()
                if found is None or form is None:
                    return self._redirect("/login")
                sid, s = found
                if not hmac.compare_digest(form.get("csrf", ""), s.csrf):
                    return self._send(
                        403, _page("Forbidden", "<p>invalid CSRF token</p>")
                    )
                app.sessions.delete(sid)
                self._audit(event="logout", user=s.user, source_ip=ip)
                self._redirect("/login", [self._set_cookie(COOKIE, "", https, 0)])

            def _shown(self) -> frozenset[str]:
                """Navigation entries for the screens that are actually enabled."""
                shown: set[str] = set()
                if app.ui is not None:
                    shown.add("stacks")
                if app.catalog_ui is not None:
                    shown |= {"catalog", "clients", "status"}
                return frozenset(shown)

            def _stacks_ui(self, path: str, ip: str) -> None:
                found = self._session(ip)
                if found is None:
                    return self._redirect("/login")
                is_stacks = path == "/stacks" or path.startswith("/stacks/")
                ui: Any = app.ui if is_stacks else app.catalog_ui
                if ui is None:
                    return self._send(404, _page("Not found", "<p>not found</p>"))
                _, s = found
                form: dict[str, str] = {}
                if self.command == "POST":
                    parsed = self._form(ui.max_form_bytes, 400)
                    if parsed is None:
                        return self._send(
                            400, _page("Bad request", "<p>invalid form</p>")
                        )
                    if not hmac.compare_digest(parsed.get("csrf", ""), s.csrf):
                        return self._send(
                            403, _page("Forbidden", "<p>invalid CSRF token</p>")
                        )
                    form = parsed
                query = {
                    k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()
                }
                res = ui.handle(self.command, path, query, form, s.user, s.csrf)
                active = path.strip("/").split("/")[0]
                embed = query.get("embed") == "1"
                nav = "" if embed else _header(active, s.csrf, self._shown())
                if "Content-Type" in res.headers:  # data (JSON), not a page
                    return self._send(res.status, res.body.encode(), res.headers)
                body = _page("ritsu admin", res.body, nav) if res.body else b""
                self._send(res.status, body, res.headers)

            def _asset(self, ip: str) -> None:
                if self._session(ip) is None:
                    return self._redirect("/login")
                self._send(
                    200,
                    STACKS_JS.encode(),
                    {"Content-Type": "text/javascript; charset=utf-8"},
                )

            def _index(self, ip: str) -> None:
                """There is no home screen: go to the first screen that is enabled."""
                found = self._session(ip)
                if found is None:
                    return self._redirect("/login")
                _, s = found
                if app.ui is not None:
                    return self._redirect("/stacks")
                if app.catalog_ui is not None:
                    return self._redirect("/catalog")
                stacks = "".join(f"<li>{html.escape(n)}</li>" for n in app.stacks())
                body = (
                    f"<h1>ritsu admin</h1><p class=muted>signed in as {html.escape(s.user)}</p>"
                    f"<ul>{stacks}</ul>"
                    "<form method=post action=/logout>"
                    f"<input type=hidden name=csrf value='{html.escape(s.csrf)}'>"
                    "<button>Sign out</button></form>"
                )
                self._send(200, _page("ritsu admin", body))

        return Handler
