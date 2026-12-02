"""The last-resort handlers answer 500 generically but tell the operator what happened."""

from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from src.admin.web.auth import CredentialStore
from src.admin.web.config import WebConfig
from src.admin.web.server import AdminWeb
from src.client_auth.service import AuthService
from src.diag import describe
from src.gateway.config import GatewayConfig
from src.gateway.server import Gateway

SECRET_MESSAGE = "secret-value-in-an-exception-message"


def boom() -> None:
    raise RuntimeError(SECRET_MESSAGE)


def caught() -> Exception:
    try:
        boom()
    except RuntimeError as exc:
        return exc
    raise AssertionError


def test_describe_gives_type_and_location_but_not_the_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RITSU_LOG_EXCEPTION_MESSAGES", raising=False)
    text = describe(caught())
    assert (
        text.startswith("RuntimeError at ")
        and "boom" in text
        and "test_diag.py" in text
    )
    assert SECRET_MESSAGE not in text
    assert (
        "/" not in text.split(" at ", 1)[1].split(":")[0]
    )  # file names only, not full paths


def test_the_message_is_opt_in_and_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RITSU_LOG_EXCEPTION_MESSAGES", "1")
    assert SECRET_MESSAGE in describe(caught())
    try:
        raise ValueError("x" * 1000)
    except ValueError as exc:
        assert len(describe(exc)) < 400


def request(
    port: int, host: str, method: str, path: str, headers: dict[str, str]
) -> tuple[int, str]:
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request(
        method,
        path,
        body=b"{}" if method == "POST" else None,
        headers={"Host": host, **headers},
    )
    r = c.getresponse()
    out = (r.status, r.read().decode())
    c.close()
    return out


@pytest.fixture
def admin(tmp_path: Path) -> Iterator[tuple[AdminWeb, int]]:
    cfg = WebConfig(
        binds=(("127.0.0.1", 0),),
        allowed_hosts=frozenset({"admin.test"}),
        allowed_cidrs=(ipaddress.ip_network("127.0.0.0/8"),),
        credentials_file=tmp_path / "c.json",
        audit_dir=tmp_path / "a",
        scrypt_n=16,
    )
    web = AdminWeb(cfg, CredentialStore(cfg.credentials_file, 16), lambda e: None)
    servers = web.make_servers()
    threading.Thread(target=servers[0].serve_forever, daemon=True).start()
    try:
        yield web, servers[0].server_address[1]
    finally:
        servers[0].shutdown()
        servers[0].server_close()


def test_admin_web_logs_the_cause_and_hides_it_from_the_client(
    admin: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    web, port = admin
    monkeypatch.delenv("RITSU_LOG_EXCEPTION_MESSAGES", raising=False)

    def explode(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(SECRET_MESSAGE)

    monkeypatch.setattr(web.sessions, "get", explode)
    with caplog.at_level(logging.ERROR, logger="ritsu.admin"):
        status, body = request(
            port, "admin.test", "GET", "/", {"Cookie": "ritsu_admin_session=anything"}
        )
    assert status == 500 and "internal error" in body
    assert (
        SECRET_MESSAGE not in body and "RuntimeError" not in body
    )  # nothing leaks to the client
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert (
        "RuntimeError at " in messages
        and "in explode" in messages
        and "in _dispatch" in messages
    )
    assert SECRET_MESSAGE not in messages


class BrokenResolver:
    def resolve(self, server: str) -> Any:
        raise RuntimeError(SECRET_MESSAGE)


def test_gateway_logs_the_cause_and_hides_it_from_the_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("RITSU_LOG_EXCEPTION_MESSAGES", raising=False)
    auth = AuthService(tmp_path / "auth.sqlite3")
    auth.create_client("muse", "Muse", "muse")
    _, token = auth.issue_token("muse")
    cfg = GatewayConfig(
        allowed_hosts=frozenset({"gw.test"}),
        state_dir=tmp_path,
        auth_db=tmp_path / "auth.sqlite3",
        access_log_dir=tmp_path / "log",
        bind="127.0.0.1",
        port=0,
    )
    srv = Gateway(cfg, auth, BrokenResolver()).make_server()  # type: ignore[arg-type]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with caplog.at_level(logging.ERROR, logger="ritsu.gateway"):
            status, body = request(
                srv.server_address[1],
                "gw.test",
                "POST",
                "/x/mcp",
                {
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
            )
    finally:
        srv.shutdown()
        srv.server_close()
    assert status == 500 and json.loads(body)["error"]["message"] == "internal error"
    assert SECRET_MESSAGE not in body and "RuntimeError" not in body
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert (
        "RuntimeError at " in messages
        and "in resolve" in messages
        and "in _route" in messages
    )
    assert SECRET_MESSAGE not in messages
