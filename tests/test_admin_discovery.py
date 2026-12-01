"""Tests for the discovery adapter (#24 PR3)."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from src.admin.discovery import Discovery
from src.admin.editor import ComposeError
from src.admin.helper.executor import DockerCompose
from src.admin.helper.server import HelperServer
from src.admin.helper_client import HelperClient
from src.admin.stacks import ManagedStacks
from src.gateway.config import RESERVED_NAMES
from src.mcp_catalog.fetch import RawCatalog
from src.mcp_catalog.registry import RegistrationError, Registry

TOOL = {"name": "t", "description": "d", "inputSchema": {"type": "object"}}
GOOD = {
    "ritsu.mcp.enable": "true",
    "ritsu.mcp.name": "netbox",
    "ritsu.mcp.endpoint": "mcp",
    "ritsu.mcp.upstream": "http://netbox-mcp:8000/mcp",
}


class FakeReader:
    def __init__(self) -> None:
        self.configs: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, bool]] = []

    def config_active(self, stack: str, *, interpolate: bool) -> dict[str, Any]:
        self.calls.append((stack, interpolate))
        if stack not in self.configs:
            raise ComposeError("stack config unavailable")
        return self.configs[stack]


class FakeFetcher:
    def __init__(self) -> None:
        self.urls: list[str] = []

    def fetch(self, url: str) -> RawCatalog:
        self.urls.append(url)
        return RawCatalog("2025-06-18", {"name": "m"}, {"tools": {}}, [dict(TOOL)])


@pytest.fixture
def env(tmp_path: Path) -> tuple[Discovery, FakeReader, Registry, FakeFetcher]:
    root = tmp_path / "stacks"
    root.mkdir()
    for n in ("netbox", "obsidian", "broken"):
        (root / n).mkdir()
    (root / "unmanaged").mkdir()
    reader = FakeReader()
    reader.configs["netbox"] = {
        "services": {
            "mcp": {"image": "x", "labels": dict(GOOD)},
            "db": {"image": "postgres", "labels": {"other": "1"}},
            "off": {"image": "x", "labels": {**GOOD, "ritsu.mcp.enable": "false"}},
        }
    }
    reader.configs["obsidian"] = {
        "services": {
            "web": {
                "image": "x",
                "labels": [
                    f"{k}={v}"
                    for k, v in {**GOOD, "ritsu.mcp.name": "obsidian"}.items()
                ],
            }
        }
    }
    stacks = ManagedStacks(
        root, ["netbox", "obsidian", "broken"]
    )  # 'unmanaged' is absent
    fetcher = FakeFetcher()
    reg = Registry(
        tmp_path / "state",
        lambda s, v: (_ for _ in ()).throw(AssertionError("replaced below")),
        fetcher,  # type: ignore[arg-type]
        reserved=RESERVED_NAMES,
        now=lambda: "2026-12-01T00:00:00Z",
    )
    disc = Discovery(stacks, reader, reg)
    reg._resolver = disc.resolver
    return disc, reader, reg, fetcher


def test_candidates_listed_with_state_and_only_enabled_services(env: Any) -> None:
    disc, _, _, _ = env
    found = disc.candidates("netbox")
    assert [(c.service, c.state) for c in found] == [("mcp", "unregistered")]
    assert found[0].candidate is not None and found[0].candidate.name == "netbox"
    # list-form labels are understood too
    assert disc.candidates("obsidian")[0].candidate.name == "obsidian"  # type: ignore[union-attr]


def test_invalid_labels_are_reported_with_reasons(env: Any) -> None:
    disc, reader, _, _ = env
    reader.configs["netbox"]["services"] = {
        "a": {"labels": {**GOOD, "ritsu.mcp.upstream": "ftp://x"}},
        "b": {"labels": {**GOOD, "ritsu.mcp.typo": "1"}},
        "c": {"labels": {k: v for k, v in GOOD.items() if k != "ritsu.mcp.name"}},
        "d": {"labels": {**GOOD, "ritsu.mcp.upstream": "http://${MCP_HOST}:8000/mcp"}},
        "e": {"labels": {**GOOD, "ritsu.mcp.name": "$NAME"}},
    }
    got = {c.service: c for c in disc.candidates("netbox")}
    assert all(c.state == "invalid" and c.candidate is None for c in got.values())
    assert "http(s)" in got["a"].reason and "unknown label" in got["b"].reason
    assert "missing label" in got["c"].reason
    assert (
        "unresolved variable" in got["d"].reason
        and "unresolved variable" in got["e"].reason
    )


def test_discovery_never_interpolates_env(env: Any) -> None:
    disc, reader, reg, _ = env
    disc.list_all()
    disc.register("netbox", "mcp")
    reg.refresh("netbox")
    assert reader.calls and all(interpolate is False for _, interpolate in reader.calls)


def test_unmanaged_and_broken_stacks(env: Any) -> None:
    disc, _, _, _ = env
    with pytest.raises(ComposeError):
        disc.candidates("unmanaged")
    found, errors = disc.list_all()
    assert {(c.stack, c.service) for c in found} == {
        ("netbox", "mcp"),
        ("obsidian", "web"),
    }
    assert [e.stack for e in errors] == [
        "broken"
    ]  # one broken stack does not hide the others


def test_register_is_explicit_and_state_follows(env: Any) -> None:
    disc, _, reg, fetcher = env
    assert reg.registrations() == {} and fetcher.urls == []  # listing registers nothing
    snap = disc.register("netbox", "mcp")
    assert snap.server == "netbox" and fetcher.urls == ["http://netbox-mcp:8000/mcp"]
    assert [c.state for c in disc.candidates("netbox")] == ["registered"]
    assert reg.registrations() == {"netbox": {"stack": "netbox", "service": "mcp"}}
    assert "netbox-mcp" not in (reg._regs).read_text()


def test_register_rejects_non_candidates_and_conflicts(env: Any) -> None:
    disc, reader, _, _ = env
    for stack, service in (("netbox", "db"), ("netbox", "off"), ("netbox", "nope")):
        with pytest.raises(RegistrationError) as ei:
            disc.register(stack, service)
        assert ei.value.reason == "not_a_candidate"
    with pytest.raises(RegistrationError) as ei:
        disc.register("unmanaged", "x")
    assert ei.value.reason == "definition_unavailable"
    disc.register("netbox", "mcp")
    reader.configs["obsidian"]["services"]["web"]["labels"] = {
        **GOOD,
        "ritsu.mcp.name": "netbox",
    }
    assert [c.state for c in disc.candidates("obsidian")] == ["name_conflict"]
    with pytest.raises(RegistrationError) as ei:
        disc.register("obsidian", "web")
    assert ei.value.reason == "name_conflict"


def test_reserved_names_cannot_be_registered(env: Any) -> None:
    disc, reader, _, _ = env
    reader.configs["netbox"]["services"]["mcp"]["labels"]["ritsu.mcp.name"] = "admin"
    with pytest.raises(RegistrationError) as ei:
        disc.register("netbox", "mcp")
    assert ei.value.reason == "invalid_or_reserved_name"


def test_refresh_re_reads_the_definition_from_files(env: Any) -> None:
    disc, reader, reg, fetcher = env
    disc.register("netbox", "mcp")
    reader.configs["netbox"]["services"]["mcp"]["labels"]["ritsu.mcp.upstream"] = (
        "http://moved:9000/mcp"
    )
    assert reg.refresh("netbox") is not None
    assert (
        fetcher.urls[-1] == "http://moved:9000/mcp"
    )  # the file is the source of truth


def test_refresh_failures_keep_the_previous_snapshot(env: Any) -> None:
    disc, reader, reg, _ = env
    before = disc.register("netbox", "mcp")
    # name changed in the file -> explicit mismatch
    reader.configs["netbox"]["services"]["mcp"]["labels"]["ritsu.mcp.name"] = "renamed"
    with pytest.raises(RegistrationError) as ei:
        reg.refresh("netbox")
    assert ei.value.reason == "definition_mismatch"
    # service removed, labels broken, stack gone
    reader.configs["netbox"]["services"]["mcp"]["labels"]["ritsu.mcp.name"] = "netbox"
    del reader.configs["netbox"]["services"]["mcp"]["labels"]["ritsu.mcp.upstream"]
    with pytest.raises(RegistrationError) as ei:
        reg.refresh("netbox")
    assert ei.value.reason == "definition_invalid"
    del reader.configs["netbox"]
    with pytest.raises(RegistrationError) as ei:
        reg.refresh("netbox")
    assert ei.value.reason == "definition_unavailable"
    kept = reg.get("netbox")
    assert kept is not None and kept.hash == before.hash
    results = reg.refresh_all()
    assert isinstance(results["netbox"], RegistrationError)


FAKE_DOCKER = """#!/bin/sh
echo "$*" >> {log}
cat {cfg}
"""


@pytest.fixture
def served(tmp_path: Path) -> Iterator[tuple[HelperClient, Path, Path]]:
    root = tmp_path / "stacks"
    (root / "netbox").mkdir(parents=True)
    (root / "netbox" / "compose.yml").write_text("{}")
    log, cfg = tmp_path / "docker.log", tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"services": {"mcp": {"labels": GOOD}}}))
    fake = tmp_path / "docker"
    fake.write_text(FAKE_DOCKER.format(log=log, cfg=cfg))
    fake.chmod(0o755)
    stacks = ManagedStacks(root, ["netbox"])
    srv = HelperServer(
        tmp_path / "h.sock", DockerCompose(stacks, str(fake)), os.getuid()
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield HelperClient(tmp_path / "h.sock", timeout=10), log, tmp_path
    finally:
        srv.shutdown()
        srv.server_close()


def test_end_to_end_through_the_helper_uses_no_interpolate(served: Any) -> None:
    client, log, tmp = served
    stacks = ManagedStacks(tmp / "stacks", ["netbox"])
    reg = Registry(tmp / "state", lambda s, v: None, FakeFetcher())  # type: ignore[arg-type,return-value]
    disc = Discovery(stacks, client, reg)
    found = disc.candidates("netbox")
    assert [(c.service, c.state) for c in found] == [("mcp", "unregistered")]
    assert "config --format json --no-interpolate" in log.read_text()
