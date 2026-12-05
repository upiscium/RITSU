"""Offline tests for the MCP catalog (#21). Uses an in-process mock MCP server."""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from src.mcp_catalog.fetch import (
    AUTH_REQUIRED,
    PROTOCOL,
    REDIRECT,
    UNREACHABLE,
    McpFetcher,
)
from src.mcp_catalog.labels import Candidate, LabelError, parse_candidate
from src.mcp_catalog.registry import RegistrationError, Registry
from src.mcp_catalog.snapshot import classify_effect


def tool(
    name: str, desc: str = "d", ann: dict[str, Any] | None = None
) -> dict[str, Any]:
    t: dict[str, Any] = {
        "name": name,
        "description": desc,
        "inputSchema": {"type": "object"},
    }
    if ann is not None:
        t["annotations"] = ann
    return t


class Mock:
    def __init__(self) -> None:
        self.tools = [tool("a", ann={"readOnlyHint": True}), tool("b")]
        self.caps: dict[str, Any] = {"tools": {}}
        self.page = 100
        self.mode = "normal"  # normal | auth | redirect | badjson | sse
        self.resources = [{"uri": "file:///x", "name": "x"}]
        self.prompts = [{"name": "p"}]
        self.methods: list[str] = []
        self.session_seen: list[str | None] = []


@pytest.fixture
def mock() -> Iterator[tuple[Mock, str]]:
    state = Mock()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            pass

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.methods.append(body["method"])
            state.session_seen.append(self.headers.get("Mcp-Session-Id"))
            if state.mode == "auth":
                self.send_response(401)
                self.end_headers()
                return
            if state.mode == "redirect":
                self.send_response(307)
                self.send_header("Location", "http://127.0.0.1:1/")
                self.end_headers()
                return
            if "id" not in body:
                self.send_response(202)
                self.end_headers()
                return
            if state.mode == "badjson":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"not json")
                return
            m, p = body["method"], body.get("params", {})
            if m == "initialize":
                res: dict[str, Any] = {
                    "protocolVersion": "2025-06-18",
                    "serverInfo": {"name": "mock", "version": "1"},
                    "capabilities": state.caps,
                }
            elif m == "tools/list":
                start = int(p.get("cursor", 0))
                chunk = state.tools[start : start + state.page]
                res = {"tools": chunk}
                if start + state.page < len(state.tools):
                    res["nextCursor"] = str(start + state.page)
            elif m == "resources/list":
                res = {"resources": state.resources}
            elif m == "prompts/list":
                res = {"prompts": state.prompts}
            else:
                res = {}
            payload = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": res})
            self.send_response(200)
            if state.mode == "sse":
                self.send_header("Content-Type", "text/event-stream")
                payload = f"event: message\ndata: {payload}\n\n"
            else:
                self.send_header("Content-Type", "application/json")
            if m == "initialize":
                self.send_header("Mcp-Session-Id", "sess-1")
            self.end_headers()
            self.wfile.write(payload.encode())

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield state, f"http://127.0.0.1:{srv.server_address[1]}/mcp"
    finally:
        srv.shutdown()
        srv.server_close()


def cand(url: str, name: str = "netbox") -> Candidate:
    return Candidate("stack1", "svc", name, "mcp", url)


def make_registry(tmp: Path, url: str) -> Registry:
    def resolver(stack: str, service: str) -> Candidate:
        return cand(url)

    return Registry(
        tmp, resolver, McpFetcher(timeout=3), now=lambda: "2026-11-30T00:00:00Z"
    )


# AC-CAT-01
def test_register_lists_tools(mock: tuple[Mock, str], tmp_path: Path) -> None:
    state, url = mock
    reg = make_registry(tmp_path, url)
    snap = reg.register(cand(url))
    assert [t.name for t in snap.tools] == ["a", "b"]
    assert [s.server for s in reg.list_catalog()] == ["netbox"]
    assert reg.registrations() == {"netbox": {"stack": "stack1", "service": "svc"}}
    assert (
        "tools/list" in state.methods and "notifications/initialized" in state.methods
    )
    assert "sess-1" in state.session_seen  # session id propagated


# AC-CAT-02
def test_unreachable_fails_with_reason_and_stores_nothing(tmp_path: Path) -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    reg = make_registry(tmp_path, f"http://127.0.0.1:{port}/mcp")
    with pytest.raises(RegistrationError) as ei:
        reg.register(cand(f"http://127.0.0.1:{port}/mcp"))
    assert ei.value.reason == UNREACHABLE
    assert reg.registrations() == {} and reg.list_catalog() == []


@pytest.mark.parametrize(
    "mode,code",
    [("auth", AUTH_REQUIRED), ("redirect", REDIRECT), ("badjson", PROTOCOL)],
)
def test_failure_modes(
    mock: tuple[Mock, str], tmp_path: Path, mode: str, code: str
) -> None:
    state, url = mock
    state.mode = mode
    reg = make_registry(tmp_path, url)
    with pytest.raises(RegistrationError) as ei:
        reg.register(cand(url))
    assert ei.value.reason == code
    assert reg.registrations() == {}


# AC-CAT-03
def test_refresh_reports_diff(mock: tuple[Mock, str], tmp_path: Path) -> None:
    state, url = mock
    reg = make_registry(tmp_path, url)
    reg.register(cand(url))
    state.tools = [tool("a", desc="changed", ann={"readOnlyHint": True}), tool("c")]
    diff = reg.refresh("netbox")
    assert diff is not None
    assert diff.added == ("c",) and diff.removed == ("b",)
    assert diff.changed == (("a", ("description",)),)
    again = reg.refresh("netbox")
    assert again is not None and again.empty


# AC-CAT-04
def test_catalog_rebuilds_identically_after_clear(
    mock: tuple[Mock, str], tmp_path: Path
) -> None:
    _, url = mock
    reg = make_registry(tmp_path, url)
    before = reg.register(cand(url))
    reg.clear_catalog()
    assert reg.list_catalog() == []
    assert reg.refresh("netbox") is None  # no prior snapshot
    after = reg.get("netbox")
    assert after is not None and after.hash == before.hash
    assert [t.hash for t in after.tools] == [t.hash for t in before.tools]


# AC-CAT-05
def test_undeclared_tools_classified_as_write(
    mock: tuple[Mock, str], tmp_path: Path
) -> None:
    _, url = mock
    snap = make_registry(tmp_path, url).register(cand(url))
    by = {t.name: t for t in snap.tools}
    assert not by["a"].effect.is_write
    assert by["b"].effect.is_write and by["b"].effect.destructive
    e = classify_effect(None)
    assert (e.read_only, e.destructive, e.idempotent, e.open_world) == (
        False,
        True,
        False,
        True,
    )
    assert (
        classify_effect({"readOnlyHint": "yes"}).read_only is False
    )  # non-bool ignored


def test_pagination_and_sse(mock: tuple[Mock, str], tmp_path: Path) -> None:
    state, url = mock
    state.tools = [tool(f"t{i}") for i in range(5)]
    state.page = 2
    state.mode = "sse"
    snap = make_registry(tmp_path, url).register(cand(url))
    assert len(snap.tools) == 5


def test_resources_prompts_only_when_declared(
    mock: tuple[Mock, str], tmp_path: Path
) -> None:
    state, url = mock
    reg = make_registry(tmp_path / "1", url)
    reg.register(cand(url))
    assert "resources/list" not in state.methods and "prompts/list" not in state.methods
    state.caps = {"tools": {}, "resources": {}, "prompts": {}}
    snap = make_registry(tmp_path / "2", url).register(cand(url))
    assert snap.resources and snap.prompts
    assert "resources/list" in state.methods and "prompts/list" in state.methods


def test_refresh_failure_keeps_previous_snapshot(
    mock: tuple[Mock, str], tmp_path: Path
) -> None:
    state, url = mock
    reg = make_registry(tmp_path, url)
    before = reg.register(cand(url))
    state.mode = "auth"
    with pytest.raises(RegistrationError):
        reg.refresh("netbox")
    kept = reg.get("netbox")
    assert kept is not None and kept.hash == before.hash


def test_duplicate_and_reserved_names(mock: tuple[Mock, str], tmp_path: Path) -> None:
    _, url = mock
    reg = Registry(
        tmp_path, lambda s, v: cand(url), McpFetcher(), reserved=frozenset({"admin"})
    )
    with pytest.raises(RegistrationError):
        reg.register(cand(url, name="admin"))
    reg.register(cand(url))
    with pytest.raises(RegistrationError) as ei:
        reg.register(cand(url))
    assert ei.value.reason == "already_registered"
    reg.unregister("netbox")
    assert reg.registrations() == {} and reg.list_catalog() == []


def test_registration_file_holds_no_definition(
    mock: tuple[Mock, str], tmp_path: Path
) -> None:
    _, url = mock
    make_registry(tmp_path, url).register(cand(url))
    text = (tmp_path / "registrations.json").read_text()
    assert url not in text and "upstream" not in text


def test_labels() -> None:
    ok = {
        "ritsu.mcp.enable": "true",
        "ritsu.mcp.name": "netbox",
        "ritsu.mcp.endpoint": "/mcp/",
        "ritsu.mcp.upstream": "http://netbox-mcp:8000/mcp",
    }
    c = parse_candidate("s", "svc", ok)
    assert c is not None and c.endpoint == "mcp" and c.health is None
    assert parse_candidate("s", "svc", {}) is None
    assert parse_candidate("s", "svc", {"ritsu.mcp.enable": "false"}) is None
    bad = [
        {**ok, "ritsu.mcp.name": "Bad Name"},
        {**ok, "ritsu.mcp.endpoint": "a/../b"},
        {**ok, "ritsu.mcp.upstream": "ftp://x"},
        {**ok, "ritsu.mcp.upstream": "http://u:p@x/"},
        {**ok, "ritsu.mcp.typo": "1"},
        {k: v for k, v in ok.items() if k != "ritsu.mcp.upstream"},
    ]
    for labels in bad:
        with pytest.raises(LabelError):
            parse_candidate("s", "svc", labels)


# AC-ID-01 / AC-ID-05: the identity declaration is parsed, stored and follows a re-fetch
def test_identity_label_is_parsed_and_only_header_is_accepted() -> None:
    ok = {
        "ritsu.mcp.enable": "true",
        "ritsu.mcp.name": "kasane",
        "ritsu.mcp.endpoint": "mcp",
        "ritsu.mcp.upstream": "http://kasane:8000/mcp",
    }
    plain = parse_candidate("s", "svc", ok)
    assert plain is not None and plain.identity is None  # no label: nothing is sent
    declared = parse_candidate("s", "svc", {**ok, "ritsu.mcp.identity": "header"})
    assert declared is not None and declared.identity == "header"
    for value in ("", "body", "Header", "true"):
        with pytest.raises(LabelError):
            parse_candidate("s", "svc", {**ok, "ritsu.mcp.identity": value})


def test_identity_declaration_is_stored_and_a_change_shows_up_on_refresh(
    mock: tuple[Mock, str], tmp_path: Path
) -> None:
    _state, url = mock
    current: dict[str, str | None] = {"identity": None}

    def resolver(stack: str, service: str) -> Candidate:
        return Candidate(
            "stack1", "svc", "netbox", "mcp", url, None, current["identity"]
        )

    reg = Registry(
        tmp_path, resolver, McpFetcher(timeout=3), now=lambda: "2026-11-30T00:00:00Z"
    )
    first = reg.register(resolver("stack1", "svc"))
    assert first.identity is None and "identity" not in first.to_dict()
    current["identity"] = "header"  # the label was added to the compose file
    diff = reg.refresh("netbox")
    assert diff is not None and diff.identity_changed and not diff.empty
    stored = reg.get("netbox")
    assert stored is not None and stored.identity == "header"
    assert (
        stored.hash == first.hash
    )  # a declaration, not server content: the hash is stable
    again = reg.refresh("netbox")
    assert again is not None and again.empty
    current["identity"] = None  # and removed again
    removed = reg.refresh("netbox")
    assert removed is not None and removed.identity_changed
    final = reg.get("netbox")
    assert final is not None and final.identity is None
