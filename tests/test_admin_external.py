"""Tests for external (remote) MCP server registration (#24 / #25 follow-up)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from src.admin.discovery import Discovery
from src.admin.editor import ComposeError, StackEditor
from src.admin.external import EXTERNAL_STACK, ExternalServers
from src.admin.stacks import ManagedStacks, NotManaged
from src.admin.update import Updater
from src.mcp_catalog.fetch import RawCatalog
from src.mcp_catalog.registry import RegistrationError, Registry

TOML = """
[[server]]
name = "netbox"
endpoint = "netbox"
upstream = "http://upstream-a:8766/mcp"

[[server]]
name = "obsidian"
endpoint = "obsidian"
upstream = "http://upstream-b:8765/mcp"
"""


class Reader:
    def __init__(self) -> None:
        self.cfg: dict[str, Any] = {}

    def config_active(self, stack: str, *, interpolate: bool) -> dict[str, Any]:
        if stack not in self.cfg:
            raise ComposeError("stack config unavailable")
        return self.cfg[stack]  # type: ignore[no-any-return]


class Fetcher:
    def __init__(self) -> None:
        self.urls: list[str] = []

    def fetch(self, url: str) -> RawCatalog:
        self.urls.append(url)
        tool = {"name": "t", "description": "d", "inputSchema": {"type": "object"}}
        return RawCatalog("2025-06-18", {"name": "m"}, {"tools": {}}, [tool])


@pytest.fixture
def env(
    tmp_path: Path,
) -> tuple[Discovery, Path, Registry, Fetcher, Reader, ManagedStacks]:
    root = tmp_path / "stacks"
    (root / "local").mkdir(parents=True)
    path = tmp_path / "external_servers.toml"
    path.write_text(TOML)
    reader, fetcher = Reader(), Fetcher()
    reader.cfg["local"] = {
        "services": {
            "mcp": {
                "labels": {
                    "ritsu.mcp.enable": "true",
                    "ritsu.mcp.name": "local-mcp",
                    "ritsu.mcp.endpoint": "local",
                    "ritsu.mcp.upstream": "http://local-mcp:9000/mcp",
                }
            }
        }
    }
    stacks = ManagedStacks(root, ["local"])
    reg = Registry(
        tmp_path / "state",
        lambda s, v: (_ for _ in ()).throw(AssertionError("wired below")),
        fetcher,  # type: ignore[arg-type]
        now=lambda: "2026-12-02T00:00:00Z",
    )
    disc = Discovery(stacks, reader, reg, ExternalServers(path))
    reg._resolver = disc.resolver
    return disc, path, reg, fetcher, reader, stacks


def test_external_servers_are_listed_next_to_local_candidates(env: Any) -> None:
    disc, _, _, _, _, _ = env
    found, errors = disc.list_all()
    assert errors == []
    got = {(c.stack, c.service): c.state for c in found}
    assert got == {
        ("local", "mcp"): "unregistered",
        (EXTERNAL_STACK, "netbox"): "unregistered",
        (EXTERNAL_STACK, "obsidian"): "unregistered",
    }


def test_register_external_uses_the_same_path_and_records_a_pointer_only(
    env: Any,
) -> None:
    disc, _, reg, fetcher, _, _ = env
    snap = disc.register(EXTERNAL_STACK, "netbox")
    assert snap.server == "netbox" and snap.endpoint == "netbox"
    assert fetcher.urls == ["http://upstream-a:8766/mcp"]
    assert reg.registrations() == {
        "netbox": {"stack": EXTERNAL_STACK, "service": "netbox"}
    }
    assert "upstream-a" not in reg._regs.read_text()
    states = {c.service: c.state for c in disc.candidates(EXTERNAL_STACK)}
    assert states == {"netbox": "registered", "obsidian": "unregistered"}


def test_refresh_rereads_the_file_and_failures_keep_the_snapshot(env: Any) -> None:
    disc, path, reg, fetcher, _, _ = env
    before = disc.register(EXTERNAL_STACK, "netbox")
    path.write_text(TOML.replace("upstream-a", "moved-host"))
    assert reg.refresh("netbox") is not None
    assert (
        fetcher.urls[-1] == "http://moved-host:8766/mcp"
    )  # the file is the source of truth
    path.write_text(TOML.replace('name = "netbox"', 'name = "renamed"', 1))
    with pytest.raises(RegistrationError) as ei:
        reg.refresh("netbox")
    assert (
        ei.value.reason == "definition_unavailable"
    )  # the entry for this name is gone
    path.write_text(
        TOML.replace('upstream = "http://upstream-a:8766/mcp"', 'upstream = "ftp://x"')
    )
    with pytest.raises(RegistrationError) as ei:
        reg.refresh("netbox")
    assert ei.value.reason == "definition_invalid"
    path.write_text("not [valid toml")
    with pytest.raises(RegistrationError) as ei:
        reg.refresh("netbox")
    assert ei.value.reason == "definition_unavailable"
    kept = reg.get("netbox")
    assert kept is not None and kept.tools == before.tools


def test_invalid_entries_are_reported_not_registered(env: Any) -> None:
    disc, path, _, _, _, _ = env
    path.write_text(
        """
[[server]]
name = "ok"
endpoint = "ok"
upstream = "http://h:1/mcp"

[[server]]
name = "bad-scheme"
endpoint = "x"
upstream = "ftp://h/mcp"

[[server]]
name = "creds"
endpoint = "x"
upstream = "http://user:pw@h/mcp"

[[server]]
name = "typo"
endpoint = "x"
upstream = "http://h/mcp"
upstrem = "http://other/mcp"

[[server]]
name = "no-upstream"
endpoint = "x"

[[server]]
name = "disabled"
endpoint = "x"
upstream = "http://h/mcp"
enable = false

[[server]]
endpoint = "x"
upstream = "http://h/mcp"
"""
    )
    got = {c.service: c for c in disc.candidates(EXTERNAL_STACK)}
    assert got["ok"].state == "unregistered"
    for bad in ("bad-scheme", "creds", "typo", "no-upstream", "entry-7"):
        assert got[bad].state == "invalid", bad
    assert "disabled" not in got  # enable=false is not a candidate
    with pytest.raises(RegistrationError) as ei:
        disc.register(EXTERNAL_STACK, "bad-scheme")
    assert ei.value.reason == "not_a_candidate"


def test_file_level_errors_do_not_hide_local_stacks(env: Any) -> None:
    disc, path, _, _, _, _ = env
    path.write_text(
        '[[server]]\nname = "a"\n\n[[server]]\nname = "a"\n'
    )  # duplicate names
    found, errors = disc.list_all()
    assert [c.stack for c in found] == ["local"]
    assert [e.stack for e in errors] == [EXTERNAL_STACK]
    path.write_text("server = 5")
    assert [e.stack for e in disc.list_all()[1]] == [EXTERNAL_STACK]


def test_name_conflicts_across_local_and_external(env: Any) -> None:
    disc, path, _, _, _, _ = env
    disc.register("local", "mcp")  # registers the name "local-mcp"
    path.write_text(TOML.replace('name = "netbox"', 'name = "local-mcp"', 1))
    states = {c.service: c.state for c in disc.candidates(EXTERNAL_STACK)}
    assert states["local-mcp"] == "name_conflict"
    with pytest.raises(RegistrationError) as ei:
        disc.register(EXTERNAL_STACK, "local-mcp")
    assert ei.value.reason == "name_conflict"


def test_external_servers_can_never_be_edited_or_updated(
    env: Any, tmp_path: Path
) -> None:
    _, _, _, _, _, stacks = env
    (
        tmp_path / "stacks" / EXTERNAL_STACK
    ).mkdir()  # even a directory with that name is not a stack
    assert stacks.list() == ["local"]
    with pytest.raises(NotManaged):
        stacks.path(EXTERNAL_STACK)
    editor = StackEditor(stacks, runner=None)  # type: ignore[arg-type]
    with pytest.raises(NotManaged):
        editor.propose(EXTERNAL_STACK, env_edits={"A": "1"})
    updater = Updater(stacks, ops=None, refresh_catalog=lambda s: {})  # type: ignore[arg-type]
    with pytest.raises(NotManaged):
        updater.update(EXTERNAL_STACK, "admin")


def test_without_a_configured_file_nothing_external_is_listed(
    env: Any, tmp_path: Path
) -> None:
    _disc, _, reg, _, reader, stacks = env
    plain = Discovery(stacks, reader, reg)  # no ExternalServers at all
    assert [c.stack for c in plain.list_all()[0]] == ["local"]
    with pytest.raises(RegistrationError) as ei:
        plain.register(EXTERNAL_STACK, "netbox")
    assert ei.value.reason == "definition_unavailable"
    missing = Discovery(stacks, reader, reg, ExternalServers(tmp_path / "absent.toml"))
    assert [c.stack for c in missing.list_all()[0]] == ["local"]
