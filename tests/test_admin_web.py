"""Tests for admin web authentication, sessions, CSRF and network rules (#24 PR5)."""

from __future__ import annotations

import http.client
import io
import ipaddress
import json
import re
import secrets
import stat
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from src.admin.audit import AuditError, AuditLog
from src.admin.web import __main__ as web_main
from src.admin.web.auth import (
    CredentialError,
    CredentialStore,
    SessionStore,
    Throttle,
    hash_password,
    verify_hash,
)
from src.admin.web.config import WebConfig
from src.admin.web.server import COOKIE, AdminWeb

PASSWORD = "pw-" + secrets.token_hex(8)
HOST = "admin.test"


def nets(*items: str) -> tuple[Any, ...]:
    return tuple(ipaddress.ip_network(i) for i in items)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class Client:
    def __init__(self, port: int, host: str = HOST) -> None:
        self.port, self.host = port, host
        self.jar: dict[str, str] = {}
        self.set_cookies: list[str] = []

    def request(
        self,
        method: str,
        path: str,
        form: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], str]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": self.host, **(headers or {})}
        if self.jar:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.jar.items())
        body = None
        if form is not None:
            from urllib.parse import urlencode

            body = urlencode(form).encode()
            h["Content-Type"] = "application/x-www-form-urlencoded"
        conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        text = r.read().decode()
        self.set_cookies = [v for k, v in r.getheaders() if k.lower() == "set-cookie"]
        for c in self.set_cookies:
            name, _, rest = c.partition("=")
            value = rest.split(";")[0]
            if "Max-Age=0" in c:
                self.jar.pop(name, None)
            else:
                self.jar[name] = value
        out = (r.status, {k.lower(): v for k, v in r.getheaders()}, text)
        conn.close()
        return out

    def csrf_from(self, page: str) -> str:
        m = re.search(r"name=csrf value='([^']+)'", page)
        assert m
        return m.group(1)

    def login(
        self, user: str = "admin", password: str = PASSWORD
    ) -> tuple[int, dict[str, str], str]:
        _, _, page = self.request("GET", "/login")
        return self.request(
            "POST",
            "/login",
            {"csrf": self.csrf_from(page), "user": user, "password": password},
        )


class Env:
    def __init__(self, tmp: Path, **cfg: Any) -> None:
        self.clock = Clock()
        self.events: list[dict[str, Any]] = []
        self.audit_fail: Callable[[dict[str, Any]], bool] = lambda e: False
        base: dict[str, Any] = {
            "binds": (("127.0.0.1", 0),),
            "allowed_hosts": frozenset({HOST}),
            "allowed_cidrs": nets("127.0.0.0/8"),
            "credentials_file": tmp / "creds.json",
            "audit_dir": tmp / "audit",
            "scrypt_n": 16,
        }
        self.cfg = WebConfig(**{**base, **cfg})
        self.creds = CredentialStore(self.cfg.credentials_file, 16)
        self.creds.set_password("admin", PASSWORD)

        def audit(event: dict[str, Any]) -> None:
            if self.audit_fail(event):
                raise AuditError("disk full")
            self.events.append(event)

        self.web = AdminWeb(
            self.cfg, self.creds, audit, lambda: ["netbox", "obsidian"], self.clock
        )
        self.servers = self.web.make_servers()
        for s in self.servers:
            threading.Thread(target=s.serve_forever, daemon=True).start()
        self.ports = [s.server_address[1] for s in self.servers]

    def client(self) -> Client:
        return Client(self.ports[0])

    def close(self) -> None:
        for s in self.servers:
            s.shutdown()
            s.server_close()


@pytest.fixture
def make(tmp_path: Path) -> Iterator[Callable[..., Env]]:
    made: list[Env] = []

    def factory(**cfg: Any) -> Env:
        e = Env(tmp_path / f"e{len(made)}", **cfg)
        made.append(e)
        return e

    yield factory
    for e in made:
        e.close()


def test_login_session_and_cookie_flags(make: Any) -> None:
    env = make()
    c = env.client()
    assert c.request("GET", "/")[0:2][0] == 303  # unauthenticated -> login
    status, _, _page = c.request("GET", "/login")
    assert (
        status == 200
        and "HttpOnly" in c.set_cookies[0]
        and "SameSite=Strict" in c.set_cookies[0]
    )
    status, headers, _ = c.login()
    assert status == 303 and headers["location"] == "/"
    session_cookie = next(x for x in c.set_cookies if x.startswith(COOKIE))
    assert "HttpOnly" in session_cookie and "SameSite=Strict" in session_cookie
    assert "Secure" not in session_cookie  # plain-HTTP (tailnet-style) path
    status, _, body = c.request("GET", "/")
    assert status == 200 and "signed in as admin" in body and "netbox" in body
    assert any(
        e["event"] == "login_success" and e["user"] == "admin" for e in env.events
    )


def test_security_headers_on_every_response(make: Any) -> None:
    env = make()
    c = env.client()
    for path in ("/login", "/healthz", "/nope"):
        _, h, _ = c.request("GET", path)
        assert (
            h["cache-control"] == "no-store"
            and h["x-content-type-options"] == "nosniff"
        )
        assert "default-src 'none'" in h["content-security-policy"]
        assert h["x-frame-options"] == "DENY" and h["referrer-policy"] == "no-referrer"


def test_wrong_credentials_and_nothing_sensitive_is_logged(make: Any) -> None:
    env = make()
    c = env.client()
    bad_pw = "wrong-" + secrets.token_hex(6)
    assert c.login("admin", bad_pw)[0] == 401
    assert (
        c.login("nosuchuser-xyz", PASSWORD)[0] == 401
    )  # same answer for unknown users
    text = json.dumps(env.events)
    for secret in (bad_pw, PASSWORD, "nosuchuser-xyz"):
        assert secret not in text
    assert [e["event"] for e in env.events] == ["login_failure", "login_failure"]
    assert all(e["source_ip"] == "127.0.0.1" and "user" not in e for e in env.events)


def test_login_requires_matching_csrf_token(make: Any) -> None:
    env = make()
    c = env.client()
    c.request("GET", "/login")
    status, _, _ = c.request(
        "POST", "/login", {"csrf": "forged", "user": "admin", "password": PASSWORD}
    )
    assert status == 400
    c2 = env.client()  # no cookie at all
    assert (
        c2.request(
            "POST", "/login", {"csrf": "x", "user": "admin", "password": PASSWORD}
        )[0]
        == 400
    )
    assert not any(e["event"] == "login_success" for e in env.events)


def test_throttling_blocks_even_the_right_password_then_recovers(make: Any) -> None:
    env = make(max_failures=3, failure_window=60)
    c = env.client()
    for _ in range(3):
        assert c.login("admin", "wrong-password-x")[0] == 401
    status, headers, _ = c.login("admin", PASSWORD)
    assert status == 429 and int(headers["retry-after"]) > 0
    assert any(e["event"] == "login_throttled" for e in env.events)
    env.clock.t += 61
    assert c.login("admin", PASSWORD)[0] == 303


def test_throttle_keys_are_independent_per_ip_and_account() -> None:
    t = Throttle(lambda: 0.0, max_failures=2, window=100)
    ip_a, ip_b = Throttle.key("ip", "1.1.1.1"), Throttle.key("ip", "2.2.2.2")
    user = Throttle.key("user", "admin")
    t.failure([ip_a, user])
    t.failure([ip_a, user])
    assert t.retry_after([ip_a]) and t.retry_after([user])  # both limited
    assert t.retry_after([ip_b]) == 0  # another address is unaffected
    assert t.retry_after([ip_b, user]) > 0  # but the targeted account stays protected
    t.success([ip_a, user])
    assert t.retry_after([ip_a, user]) == 0


def test_logout_needs_csrf_and_invalidates_the_session(make: Any) -> None:
    env = make()
    c = env.client()
    c.login()
    _, _, body = c.request("GET", "/")
    token = c.csrf_from(body)
    assert c.request("POST", "/logout", {"csrf": "wrong"})[0] == 403
    assert c.request("GET", "/")[0] == 200  # still signed in
    assert c.request("POST", "/logout", {"csrf": token})[0] == 303
    assert c.request("GET", "/")[0] == 303
    assert any(e["event"] == "logout" for e in env.events)


def test_session_idle_and_absolute_expiry_and_ip_binding() -> None:
    clock = Clock()
    store = SessionStore(clock, idle=100, absolute=300)
    sid, _ = store.create("admin", "10.0.0.1")
    assert store.get(sid, "10.0.0.1") is not None
    assert store.get(sid, "10.0.0.2") is None  # bound to the address that logged in
    clock.t += 90
    assert store.get(sid, "10.0.0.1") is not None  # activity extends the idle window
    clock.t += 90
    assert store.get(sid, "10.0.0.1") is not None
    clock.t += 90  # 270s after creation: still within the absolute limit
    assert store.get(sid, "10.0.0.1") is not None
    clock.t += 40  # 310s after creation, only 40s idle: the absolute limit applies
    assert store.get(sid, "10.0.0.1") is None
    sid2, _ = store.create("admin", "10.0.0.1")
    clock.t += 101
    assert store.get(sid2, "10.0.0.1") is None  # idle limit


def test_source_allow_list_and_forwarding_headers_only_from_trusted_proxies(
    make: Any,
) -> None:
    env = make(trusted_proxies=nets("127.0.0.1/32"))
    c = env.client()
    assert c.request("GET", "/login", headers={"X-Forwarded-For": "8.8.8.8"})[0] == 403
    assert (
        c.request("GET", "/login", headers={"X-Forwarded-For": "127.0.0.9"})[0] == 200
    )
    assert any(
        e["event"] == "request_denied" and e["reason"] == "source" for e in env.events
    )
    untrusted = make()  # no trusted proxies: the forged header is ignored
    assert (
        untrusted.client().request(
            "GET", "/login", headers={"X-Forwarded-For": "8.8.8.8"}
        )[0]
        == 200
    )
    outside = make(allowed_cidrs=nets("10.0.0.0/8"))
    assert outside.client().request("GET", "/healthz")[0] == 403


def test_host_header_must_be_allowed(make: Any) -> None:
    env = make()
    assert Client(env.ports[0], host="evil.example").request("GET", "/login")[0] == 421
    assert Client(env.ports[0], host=f"{HOST}:8443").request("GET", "/login")[0] == 200


def test_lan_requires_https_through_a_trusted_proxy(make: Any) -> None:
    env = make(
        allowed_cidrs=nets("127.0.0.0/8", "10.12.0.0/16"),
        https_required_cidrs=nets("10.12.0.0/16"),
        trusted_proxies=nets("127.0.0.1/32"),
    )
    lan = {"X-Forwarded-For": "10.12.5.5"}
    c = env.client()
    assert (
        c.request("GET", "/login", headers={**lan, "X-Forwarded-Proto": "http"})[0]
        == 403
    )
    assert (
        c.request("GET", "/login", headers=lan)[0] == 403
    )  # no proto header = not HTTPS
    assert any(e["reason"] == "https_required" for e in env.events)
    secure = {**lan, "X-Forwarded-Proto": "https"}
    _, _, page = c.request("GET", "/login", headers=secure)
    assert "Secure" in c.set_cookies[0]
    status, _, _ = c.request(
        "POST",
        "/login",
        {"csrf": c.csrf_from(page), "user": "admin", "password": PASSWORD},
        headers=secure,
    )
    assert status == 303 and "Secure" in next(
        x for x in c.set_cookies if x.startswith(COOKIE)
    )
    assert c.request("GET", "/", headers=secure)[0] == 200
    assert c.request("GET", "/", headers={**lan, "X-Forwarded-Proto": "http"})[0] == 403
    direct = (
        env.client()
    )  # tailnet-style source (not in the HTTPS-required range): HTTP is fine
    assert direct.request("GET", "/login")[0] == 200


def test_session_cannot_be_replayed_from_another_address(make: Any) -> None:
    env = make(allowed_cidrs=nets("127.0.0.0/8"), trusted_proxies=nets("127.0.0.1/32"))
    c = env.client()
    c.login()
    assert c.request("GET", "/", headers={"X-Forwarded-For": "127.0.0.1"})[0] == 200
    assert c.request("GET", "/", headers={"X-Forwarded-For": "127.0.0.77"})[0] == 303


def test_methods_and_unknown_paths(make: Any) -> None:
    env = make()
    c = env.client()
    assert c.request("PUT", "/login")[0] == 405 and c.request("DELETE", "/")[0] == 405
    assert c.request("GET", "/nope")[0] == 404 and c.request("GET", "/logout")[0] == 404


def test_audit_failure_blocks_login(make: Any) -> None:
    env = make()
    env.audit_fail = lambda e: e["event"] == "login_success"
    c = env.client()
    assert c.login()[0] == 503
    assert COOKIE not in c.jar  # no session was created
    assert c.request("GET", "/")[0] == 303


def test_multiple_bind_addresses_serve_the_same_app(make: Any) -> None:
    env = make(binds=(("127.0.0.1", 0), ("127.0.0.1", 0)))
    assert len(env.ports) == 2 and env.ports[0] != env.ports[1]
    for port in env.ports:
        assert Client(port).request("GET", "/healthz")[0] == 200


def test_password_hashing_and_credential_file_rules(tmp_path: Path) -> None:
    h = hash_password("a-long-enough-password", n=16)
    assert h.startswith("scrypt$16$") and "a-long-enough-password" not in h
    assert verify_hash(h, "a-long-enough-password") and not verify_hash(
        h, "other-password-xx"
    )
    assert hash_password("a-long-enough-password", n=16) != h  # salted
    for bad in (
        "",
        "scrypt$1$8$1$00$00",
        "md5$16$8$1$00$00",
        "scrypt$99999999$8$1$00$00",
        "garbage",
    ):
        assert not verify_hash(bad, "x")
    path = tmp_path / "c.json"
    store = CredentialStore(path, 16)
    with pytest.raises(CredentialError):
        store.set_password("admin", "short")
    store.set_password("admin", "a-long-enough-password")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "a-long-enough-password" not in path.read_text()
    assert store.verify("admin", "a-long-enough-password") and not store.verify(
        "nobody", "x"
    )
    path.chmod(0o644)
    with pytest.raises(CredentialError):
        store.verify("admin", "a-long-enough-password")


def test_audit_log_whitelist_permissions_and_retention(tmp_path: Path) -> None:
    now = datetime(2026, 12, 1, tzinfo=UTC)
    d = tmp_path / "audit"
    d.mkdir()
    (d / "admin-2025-01-01.jsonl").write_text("{}\n")
    log = AuditLog(d, retention_days=365, now=lambda: now)
    with pytest.raises(ValueError):
        log.write({"password": "x"})
    log({"event": "login_success", "user": "admin", "source_ip": "1.2.3.4"})
    files = sorted(p.name for p in d.iterdir())
    assert files == ["admin-2026-12-01.jsonl"]  # the old file was pruned
    assert stat.S_IMODE((d / files[0]).stat().st_mode) == 0o600
    later = AuditLog(d, 365, now=lambda: now + timedelta(days=1))
    later({"event": "x"})
    assert len(list(d.iterdir())) == 2


def test_set_password_cli_reads_from_stdin_not_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "web.toml"
    cfg.write_text(
        f"""[admin_web]
binds = ["127.0.0.1:0"]
allowed_hosts = ["{HOST}"]
allowed_cidrs = ["127.0.0.0/8"]
credentials_file = "{tmp_path / "creds.json"}"
audit_dir = "{tmp_path / "audit"}"
scrypt_n = 16
"""
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("a-long-enough-password\n"))
    assert web_main.main(["--config", str(cfg), "set-password", "admin"]) == 0
    assert CredentialStore(tmp_path / "creds.json", 16).verify(
        "admin", "a-long-enough-password"
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    assert web_main.main(["--config", str(cfg), "set-password", "admin"]) == 1
