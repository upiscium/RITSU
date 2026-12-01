"""The gateway opens the auth database read-only; the admin plane is the only writer (#25 §0-4)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from src.client_auth.service import Actor, AuthError, AuthService
from src.client_auth.store import StoreUnavailable
from src.gateway import __main__ as gateway_main
from src.gateway.server import Gateway
from src.mcp_catalog.fetch import RawCatalog
from src.mcp_catalog.snapshot import CatalogSnapshot, build_snapshot


def snap(*names: str, server: str = "netbox") -> CatalogSnapshot:
    tools = [
        {"name": n, "description": n, "inputSchema": {"type": "object"}} for n in names
    ]
    raw = RawCatalog("2025-06-18", {"name": "m"}, {"tools": {}}, tools)
    return build_snapshot(server, "http://x/mcp", "2026-12-02T00:00:00Z", raw)


@pytest.fixture
def pair(tmp_path: Path) -> tuple[AuthService, AuthService, str, str, CatalogSnapshot]:
    db = tmp_path / "auth.sqlite3"
    writer = AuthService(db)
    writer.create_client("muse", "Muse", "muse")
    token_id, token = writer.issue_token("muse")
    s = snap("read", "write")
    writer.approve_tools(s)
    writer.add_rule("muse", "netbox", "*", "allow")
    return writer, AuthService(db, read_only=True), token_id, token, s


def test_reader_serves_every_gateway_decision(pair: Any) -> None:
    _, reader, token_id, token, s = pair
    actor = reader.authenticate(token)
    assert actor == Actor("muse", token_id)
    assert reader.authorize(actor, "netbox", "read", s).allow
    assert [t.name for t in reader.visible_tools(actor, "netbox", s)] == [
        "read",
        "write",
    ]
    assert [r.tool for r in reader.rules("muse")] == ["*"]
    assert reader.pending_tools(snap("read", "write", "new")) == ["new"]
    assert reader.orphan_rules(s) == []
    assert [c["client_id"] for c in reader.list_clients()] == ["muse"]


def test_every_write_is_refused_and_the_file_is_untouched(
    pair: Any, tmp_path: Path
) -> None:
    _, reader, token_id, _, s = pair
    db = tmp_path / "auth.sqlite3"
    before = db.read_bytes()
    writes: list[Any] = [
        lambda: reader.create_client("x", "X", "x"),
        lambda: reader.set_enabled("muse", False),
        lambda: reader.issue_token("muse"),
        lambda: reader.revoke_token(token_id),
        lambda: reader.revoke_all("muse"),
        lambda: reader.approve_tools(s),
        lambda: reader.unpublish("netbox", "read"),
        lambda: reader.add_rule("muse", "netbox", "write", "deny", s),
        lambda: reader.remove_rule(1),
    ]
    for write in writes:
        with pytest.raises(AuthError, match="read-only"):
            write()
    assert db.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "auth.sqlite3"
    ]  # no journal/wal


def test_a_missing_database_is_not_created_by_the_reader(tmp_path: Path) -> None:
    with pytest.raises(StoreUnavailable):
        AuthService(tmp_path / "absent.sqlite3", read_only=True)
    assert list(tmp_path.iterdir()) == []


# AC-CL-02 across two instances: the writer's change is visible to the reader at once
def test_writer_changes_take_effect_for_the_reader_immediately(pair: Any) -> None:
    writer, reader, token_id, token, s = pair
    actor = reader.authenticate(token)
    assert actor is not None and reader.authorize(actor, "netbox", "write", s).allow
    writer.add_rule("muse", "netbox", "write", "deny", s)
    assert not reader.authorize(actor, "netbox", "write", s).allow
    writer.unpublish("netbox", "read")
    assert not reader.authorize(actor, "netbox", "read", s).allow
    writer.revoke_token(token_id)
    assert reader.authenticate(token) is None


def test_an_unreadable_database_authenticates_nobody(pair: Any, tmp_path: Path) -> None:
    events: list[dict[str, Any]] = []
    _, _, _, token, _ = pair
    reader = AuthService(tmp_path / "auth.sqlite3", read_only=True, oplog=events.append)
    assert reader.authenticate(token) is not None
    (tmp_path / "auth.sqlite3").write_bytes(b"this is not a database" * 100)
    assert reader.authenticate(token) is None  # fail closed, no exception
    assert [e["event"] for e in events] == ["auth_db_error"]
    assert token not in repr(events)


def test_gateway_entry_point_opens_the_database_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    cfg = tmp_path / "gw.toml"
    cfg.write_text(
        f"""[gateway]
allowed_hosts = ["gw.test"]
state_dir = "{tmp_path}"
auth_db = "{tmp_path / "auth.sqlite3"}"
access_log_dir = "{tmp_path / "log"}"
bind = "127.0.0.1"
port = 0
"""
    )
    # missing database: the gateway refuses to start (and does not create one)
    assert gateway_main.main(["--config", str(cfg)]) == 1
    assert "not found" in capsys.readouterr().err
    assert not (tmp_path / "auth.sqlite3").exists()
    AuthService(tmp_path / "auth.sqlite3")  # the admin plane creates it
    seen: dict[str, Any] = {}
    real = AuthService

    def spy(*args: Any, **kwargs: Any) -> AuthService:
        seen.update(kwargs)
        return real(*args, **kwargs)

    class Dummy:
        server_address = ("127.0.0.1", 0)

        def serve_forever(self) -> None:
            raise KeyboardInterrupt

    monkeypatch.setattr(gateway_main, "AuthService", spy)
    monkeypatch.setattr(Gateway, "make_server", lambda self: Dummy())
    assert gateway_main.main(["--config", str(cfg)]) == 0
    assert seen == {"read_only": True}
