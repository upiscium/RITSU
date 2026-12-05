"""Offline tests for client accounts, tokens and tool-level allow/deny (#23)."""

from __future__ import annotations

import stat
from pathlib import Path
from typing import Any

import pytest

from src.client_auth.__main__ import main as cli_main
from src.client_auth.service import (
    DENIED,
    NO_ALLOW,
    NO_CATALOG,
    OK,
    UNPUBLISHED,
    Actor,
    AuthError,
    AuthService,
)
from src.client_auth.tokens import parse_token
from src.mcp_catalog.fetch import RawCatalog
from src.mcp_catalog.snapshot import CatalogSnapshot, build_snapshot


def snap(*tools: tuple[str, str], server: str = "netbox") -> CatalogSnapshot:
    raw = RawCatalog(
        "2025-06-18",
        {"name": "m"},
        {"tools": {}},
        [
            {"name": n, "description": d, "inputSchema": {"type": "object"}}
            for n, d in tools
        ],
    )
    return build_snapshot(server, "http://x/mcp", "2026-11-30T00:00:00Z", raw)


class Clock:
    def __init__(self) -> None:
        self.t = "2026-11-30T00:00:00Z"

    def __call__(self) -> str:
        return self.t


@pytest.fixture
def env(tmp_path: Path) -> tuple[AuthService, Clock, list[dict[str, Any]]]:
    clock = Clock()
    events: list[dict[str, Any]] = []
    svc = AuthService(tmp_path / "auth.sqlite3", now=clock, oplog=events.append)
    svc.create_client("muse", "Muse")
    return svc, clock, events


# AC-CL-01
def test_issue_and_authenticate(env: Any) -> None:
    svc, _, _ = env
    token_id, token = svc.issue_token("muse")
    assert parse_token(token) is not None
    assert svc.authenticate(token) == Actor("muse", token_id)
    assert svc.authenticate("ritsu_" + "0" * 12 + "_" + "A" * 43) is None
    assert svc.authenticate("garbage") is None
    other = token[:-1] + ("A" if token[-1] != "A" else "B")
    assert svc.authenticate(other) is None


# AC-CL-02: revocation takes effect immediately, no restart, no cache
def test_revocation_is_immediate(env: Any) -> None:
    svc, _, _ = env
    token_id, token = svc.issue_token("muse")
    assert svc.authenticate(token) is not None
    svc.revoke_token(token_id)
    assert svc.authenticate(token) is None


def test_disabled_client_and_expiry(env: Any) -> None:
    svc, clock, _ = env
    _, token = svc.issue_token("muse", expires_at="2026-12-01T00:00:00Z")
    assert svc.authenticate(token) is not None
    clock.t = "2026-12-01T00:00:00Z"
    assert svc.authenticate(token) is None
    clock.t = "2026-11-30T00:00:00Z"
    svc.set_enabled("muse", False)
    assert svc.authenticate(token) is None
    svc.set_enabled("muse", True)
    assert svc.authenticate(token) is not None


def test_overlap_rotation_max_two_active(env: Any) -> None:
    svc, _, _ = env
    id1, t1 = svc.issue_token("muse")
    _, t2 = svc.issue_token("muse")
    with pytest.raises(AuthError):
        svc.issue_token("muse")
    svc.revoke_token(id1)
    _, t3 = svc.issue_token("muse")
    assert svc.authenticate(t1) is None
    assert svc.authenticate(t2) and svc.authenticate(t3)
    svc.revoke_all("muse")
    assert svc.authenticate(t2) is None and svc.authenticate(t3) is None


# AC-CL-03: no plaintext token in stored data or operation log
def test_no_plaintext_in_storage_or_logs(env: Any, tmp_path: Path) -> None:
    svc, _, events = env
    _, token = svc.issue_token("muse")
    secret = token.split("_", 2)[2]
    data = (tmp_path / "auth.sqlite3").read_bytes()
    assert secret.encode() not in data and token.encode() not in data
    assert secret not in repr(events) and token not in repr(events)
    mode = stat.S_IMODE((tmp_path / "auth.sqlite3").stat().st_mode)
    assert mode == 0o600


# AC-CL-04 + layered decision table
def test_decision_table(env: Any) -> None:
    svc, _, _ = env
    svc.create_client("other", "Other")
    s = snap(("read", "r"), ("write", "w"))
    actor = Actor("muse", "t")
    # nothing published -> unpublished, regardless of rules
    svc.add_rule("muse", "netbox", "*", "allow")
    assert svc.authorize(actor, "netbox", "read", s).reason == UNPUBLISHED
    svc.approve_tools(s)
    assert svc.authorize(actor, "netbox", "read", s).reason == OK
    assert svc.authorize(actor, "netbox", "write", s).reason == OK
    # deny wins over wildcard allow
    svc.add_rule("muse", "netbox", "write", "deny", s)
    assert svc.authorize(actor, "netbox", "write", s).reason == DENIED
    assert [t.name for t in svc.visible_tools(actor, "netbox", s)] == ["read"]
    # other client has no allow -> denied; unknown tool -> unpublished
    other = Actor("other", "t2")
    assert svc.authorize(other, "netbox", "read", s).reason == NO_ALLOW
    assert svc.authorize(actor, "netbox", "nope", s).reason == UNPUBLISHED
    # allow on a different server does not leak
    assert svc.authorize(actor, "obsidian", "read", s).reason == NO_CATALOG
    assert svc.authorize(actor, "netbox", "read", None).reason == NO_CATALOG
    assert svc.visible_tools(other, "netbox", s) == []


def test_new_or_changed_tools_denied_until_reapproved(env: Any) -> None:
    svc, _, _ = env
    actor = Actor("muse", "t")
    v1 = snap(("read", "r"))
    svc.add_rule("muse", "netbox", "*", "allow")
    svc.approve_tools(v1)
    assert svc.authorize(actor, "netbox", "read", v1).allow
    v2 = snap(("read", "CHANGED"), ("extra", "e"))
    assert not svc.authorize(actor, "netbox", "read", v2).allow  # changed
    assert not svc.authorize(actor, "netbox", "extra", v2).allow  # added
    assert svc.pending_tools(v2) == ["extra", "read"]
    svc.approve_tools(v2, ["read"])
    assert svc.authorize(actor, "netbox", "read", v2).allow
    assert not svc.authorize(actor, "netbox", "extra", v2).allow
    svc.unpublish("netbox", "read")
    assert not svc.authorize(actor, "netbox", "read", v2).allow


def test_rule_validation_and_orphans(env: Any) -> None:
    svc, _, _ = env
    s = snap(("read", "r"), ("gone", "g"))
    with pytest.raises(AuthError):
        svc.add_rule("muse", "netbox", "typo", "allow", s)
    with pytest.raises(AuthError):
        svc.add_rule("muse", "netbox", "read", "allow", None)
    with pytest.raises(AuthError):
        svc.add_rule("nobody", "netbox", "*", "allow")
    with pytest.raises(AuthError):
        svc.add_rule("muse", "netbox", "*", "needs_approval")
    svc.add_rule("muse", "netbox", "gone", "allow", s)
    svc.add_rule("muse", "netbox", "gone", "allow", s)  # idempotent
    assert len(svc.rules("muse")) == 1
    later = snap(("read", "r"))
    assert [r.tool for r in svc.orphan_rules(later)] == ["gone"]
    svc.remove_rule(svc.rules("muse")[0].id)
    assert svc.rules() == []


# AC-CL-05: operation log carries actor/ids, never token values
def test_oplog_has_ids_only(env: Any) -> None:
    svc, _, events = env
    token_id, token = svc.issue_token("muse")
    svc.revoke_token(token_id)
    kinds = [e["event"] for e in events]
    assert "token_issued" in kinds and "token_revoked" in kinds
    assert all(e.get("token_id") in (None, token_id) for e in events)
    assert token not in repr(events)


def test_cli_issue_prints_token_once(tmp_path: Path, capsys: Any) -> None:
    db = str(tmp_path / "cli.sqlite3")
    assert cli_main(["--db", db, "client-add", "suzka", "--name", "SUZKA"]) == 0
    assert cli_main(["--db", db, "token-issue", "suzka"]) == 0
    out = capsys.readouterr()
    token = out.out.strip()
    assert parse_token(token) is not None
    assert token not in out.err
    assert cli_main(["--db", db, "token-issue", "nobody"]) == 1


def test_deleting_a_client_removes_its_tokens_and_rules(
    env: tuple[AuthService, Clock, list[dict[str, Any]]],
) -> None:
    svc, _, events = env
    _, token = svc.issue_token("muse")
    assert svc.authenticate(token) is not None
    svc.add_rule("muse", "netbox", "*", "allow")
    svc.create_client("other", "Other")
    svc.add_rule("other", "netbox", "*", "deny")
    svc.delete_client("muse")
    assert [c["client_id"] for c in svc.list_clients()] == ["other"]
    assert svc.authenticate(token) is None
    assert [r.client_id for r in svc.rules()] == ["other"]  # nobody else is touched
    assert any(e["event"] == "client_deleted" for e in events)
    with pytest.raises(AuthError):
        svc.delete_client("muse")


def test_a_database_with_the_old_kind_column_is_migrated(tmp_path: Path) -> None:
    import sqlite3

    db = tmp_path / "old.sqlite3"
    con = sqlite3.connect(db)
    con.executescript(
        "CREATE TABLE clients (client_id TEXT PRIMARY KEY, display_name TEXT NOT NULL,"
        " kind TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1);"
        "INSERT INTO clients VALUES ('muse', 'Muse', 'muse', 1);"
    )
    con.commit()
    con.close()
    svc = AuthService(db)  # opening for writing migrates
    assert svc.list_clients() == [
        {"client_id": "muse", "display_name": "Muse", "enabled": 1}
    ]
    svc.create_client("new", "New")  # the old NOT NULL column no longer blocks inserts
    assert {c["client_id"] for c in svc.list_clients()} == {"muse", "new"}
