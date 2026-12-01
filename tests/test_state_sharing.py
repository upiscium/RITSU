"""State shared with the gateway (a different user) and the helper's allowed_user (#25)."""

from __future__ import annotations

import grp
import os
import pwd
import stat
from pathlib import Path
from typing import Any

import pytest

from src.admin.helper import __main__ as helper_main
from src.admin.helper.server import HelperServer
from src.admin.perms import SharedAccess
from src.client_auth.service import AuthService
from src.mcp_catalog.fetch import RawCatalog
from src.mcp_catalog.labels import Candidate
from src.mcp_catalog.registry import Registry

GROUP = grp.getgrgid(os.getgid()).gr_name
GID = os.getgid()


def mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


class Fetcher:
    def fetch(self, url: str) -> RawCatalog:
        tool = {"name": "t", "description": "d", "inputSchema": {"type": "object"}}
        return RawCatalog("2025-06-18", {"name": "m"}, {"tools": {}}, [tool])


def test_auth_database_is_group_readable_for_the_gateway_only_when_shared(
    tmp_path: Path,
) -> None:
    plain = tmp_path / "plain.sqlite3"
    AuthService(plain).create_client("muse", "Muse", "muse")
    assert mode(plain) == 0o600  # default: owner only

    shared = tmp_path / "shared.sqlite3"
    writer = AuthService(shared, shared=SharedAccess(group=GROUP))
    writer.create_client("muse", "Muse", "muse")
    assert mode(shared) == 0o640 and shared.stat().st_gid == GID
    reader = AuthService(shared, read_only=True)  # what the gateway does
    assert [c["client_id"] for c in reader.list_clients()] == ["muse"]


def test_an_existing_private_database_is_opened_up_when_sharing_is_turned_on(
    tmp_path: Path,
) -> None:
    db = tmp_path / "auth.sqlite3"
    AuthService(db).create_client("muse", "Muse", "muse")
    assert mode(db) == 0o600
    AuthService(db, shared=SharedAccess(group=GROUP))  # e.g. after enabling state_group
    assert mode(db) == 0o640 and db.stat().st_gid == GID


def test_registry_state_files_follow_the_same_rule(tmp_path: Path) -> None:
    for name, shared, expected in (
        ("plain", None, 0o600),
        ("shared", SharedAccess(group=GROUP), 0o640),
    ):
        reg = Registry(
            tmp_path / name,
            lambda s, v: Candidate(s, v, "x", "", ""),
            Fetcher(),  # type: ignore[arg-type]
            shared=shared,
        )
        reg.register(Candidate("local", "svc", "netbox", "mcp", "http://up:1/mcp"))
        for f in ("registrations.json", "catalog.json"):
            assert mode(tmp_path / name / f) == expected, (name, f)
        if shared:
            assert (tmp_path / name / "catalog.json").stat().st_gid == GID
        reg.unregister("netbox")  # rewrites both files: still the same modes
        assert mode(tmp_path / name / "registrations.json") == expected


def _helper_config(tmp: Path, who: str) -> Path:
    cfg = tmp / "helper.toml"
    cfg.write_text(
        f"""[helper]
stacks_root = "{tmp / "stacks"}"
managed_stacks = []
socket = "/tmp/rh{os.getpid()}.sock"
{who}
"""
    )
    return cfg


def test_helper_allowed_user_is_resolved_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    me = pwd.getpwuid(os.getuid()).pw_name
    seen: dict[str, Any] = {}

    def fake_serve(self: HelperServer, poll_interval: float = 0.5) -> None:
        seen["uid"] = self.allowed_uid
        raise KeyboardInterrupt

    monkeypatch.setattr(HelperServer, "serve_forever", fake_serve)
    assert (
        helper_main.main(
            ["--config", str(_helper_config(tmp_path, f'allowed_user = "{me}"'))]
        )
        == 0
    )
    assert seen["uid"] == os.getuid()
    # a numeric uid still works (tests), and a misspelt user fails loudly instead of defaulting
    assert (
        helper_main.main(
            ["--config", str(_helper_config(tmp_path, "allowed_uid = 4242"))]
        )
        == 0
    )
    assert seen["uid"] == 4242
    with pytest.raises(KeyError):
        helper_main.main(
            [
                "--config",
                str(_helper_config(tmp_path, 'allowed_user = "no-such-user-xyz"')),
            ]
        )
    Path(f"/tmp/rh{os.getpid()}.sock").unlink(missing_ok=True)
