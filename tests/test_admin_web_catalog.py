"""Catalog, client and status screens (#24 PR6b): publication, tokens, rules, status."""

from __future__ import annotations

import http.client
import ipaddress
import json
import re
import secrets
import threading
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from src.admin.discovery import Discovery
from src.admin.editor import ComposeError
from src.admin.external import ExternalServers
from src.admin.stacks import ManagedStacks
from src.admin.web.auth import CredentialStore
from src.admin.web.catalog_ui import CatalogUI
from src.admin.web.config import WebConfig
from src.admin.web.server import AdminWeb
from src.admin.web.wiring import build_catalog_ui
from src.client_auth.service import AuthService
from src.mcp_catalog.fetch import FetchError, RawCatalog
from src.mcp_catalog.registry import Registry

HOST = "admin.test"
PASSWORD = "pw-" + secrets.token_hex(8)
LABELS = {
    "ritsu.mcp.enable": "true",
    "ritsu.mcp.name": "netbox",
    "ritsu.mcp.endpoint": "netbox",
    "ritsu.mcp.upstream": "http://netbox-mcp:8000/mcp",
}
EXTERNAL = """
[[server]]
name = "remote"
endpoint = "remote"
upstream = "http://remote-host:9000/mcp"
"""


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


class Reader:
    def __init__(self) -> None:
        self.cfg: dict[str, Any] = {
            "local": {"services": {"mcp": {"labels": dict(LABELS)}}}
        }

    def config_active(self, stack: str, *, interpolate: bool) -> dict[str, Any]:
        if stack not in self.cfg:
            raise ComposeError("stack config unavailable")
        return self.cfg[stack]  # type: ignore[no-any-return]


class Fetcher:
    def __init__(self) -> None:
        self.tools = [
            tool("read", "reads <script>x</script>", {"readOnlyHint": True}),
            tool("write", "writes"),
        ]
        self.fail = False

    def fetch(self, url: str) -> RawCatalog:
        if self.fail:
            raise FetchError("unreachable", "connection refused")
        return RawCatalog(
            "2025-06-18", {"name": "m"}, {"tools": {}}, [dict(t) for t in self.tools]
        )


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class Client:
    def __init__(self, port: int) -> None:
        self.port = port
        self.jar: dict[str, str] = {}

    def req(
        self, method: str, path: str, form: dict[str, str] | None = None
    ) -> tuple[int, str]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        h = {"Host": HOST}
        if self.jar:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.jar.items())
        body = None
        if form is not None:
            body = urlencode(form).encode()
            h["Content-Type"] = "application/x-www-form-urlencoded"
        conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        text = r.read().decode()
        for k, v in r.getheaders():
            if k.lower() == "set-cookie":
                name, _, rest = v.partition("=")
                if "Max-Age=0" in v:
                    self.jar.pop(name, None)
                else:
                    self.jar[name] = rest.split(";")[0]
        conn.close()
        return r.status, text

    def login(self) -> None:
        _, page = self.req("GET", "/login")
        m = re.search(r"name=csrf value='([^']+)'", page)
        assert m
        status, _ = self.req(
            "POST",
            "/login",
            {"csrf": m.group(1), "user": "admin", "password": PASSWORD},
        )
        assert status == 303

    def csrf(self) -> str:
        _, page = self.req("GET", "/catalog")
        m = re.search(r"name=csrf value='([^']+)'", page)
        if not m:  # no form on the page yet: use the clients page, which always has one
            _, page = self.req("GET", "/clients")
            m = re.search(r"name=csrf value='([^']+)'", page)
        assert m
        return m.group(1)

    def post(self, path: str, **form: str) -> tuple[int, str]:
        return self.req("POST", path, {"csrf": self.csrf(), **form})


class Env:
    def __init__(self, tmp: Path, with_ui: bool = True, status: bool = True) -> None:
        self.tmp, self.clock = tmp, Clock()
        self.events: list[dict[str, Any]] = []
        (tmp / "stacks" / "local").mkdir(parents=True)
        (tmp / "external.toml").write_text(EXTERNAL)
        self.reader, self.fetcher = Reader(), Fetcher()
        stacks = ManagedStacks(tmp / "stacks", ["local"])
        holder: list[Discovery] = []
        self.registry = Registry(
            tmp / "state",
            lambda s, v: holder[0].resolver(s, v),
            self.fetcher,  # type: ignore[arg-type]
            now=lambda: "2026-12-02T00:00:00Z",
        )
        self.discovery = Discovery(
            stacks, self.reader, self.registry, ExternalServers(tmp / "external.toml")
        )
        holder.append(self.discovery)
        self.auth = AuthService(tmp / "auth.sqlite3")
        self.status_file = tmp / "status.json"
        ui = (
            CatalogUI(
                self.discovery,
                self.registry,
                self.auth,
                self.status_file if status else None,
                self.clock,
                self.events.append,
            )
            if with_ui
            else None
        )
        cfg = WebConfig(
            binds=(("127.0.0.1", 0),),
            allowed_hosts=frozenset({HOST}),
            allowed_cidrs=(ipaddress.ip_network("127.0.0.0/8"),),
            credentials_file=tmp / "creds.json",
            audit_dir=tmp / "audit",
            scrypt_n=16,
        )
        creds = CredentialStore(cfg.credentials_file, 16)
        creds.set_password("admin", PASSWORD)
        self.web = AdminWeb(
            cfg, creds, lambda e: None, stacks.list, self.clock, None, ui
        )
        self.servers = self.web.make_servers()
        for s in self.servers:
            threading.Thread(target=s.serve_forever, daemon=True).start()
        self.port = self.servers[0].server_address[1]

    def client(self) -> Client:
        c = Client(self.port)
        c.login()
        return c

    def register(self, c: Client, stack: str = "local", service: str = "mcp") -> None:
        assert c.post("/catalog/register", stack=stack, service=service)[0] == 303

    def close(self) -> None:
        for s in self.servers:
            s.shutdown()
            s.server_close()


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    e = Env(tmp_path)
    yield e
    e.close()


def test_screens_need_a_session_and_can_be_disabled(env: Env, tmp_path: Path) -> None:
    anon = Client(env.port)
    for path in ("/catalog", "/catalog/netbox", "/clients", "/clients/x", "/status"):
        assert anon.req("GET", path)[0] == 303
    assert anon.req("POST", "/catalog/register", {"csrf": "x"})[0] == 303
    off = Env(tmp_path / "off", with_ui=False)
    try:
        c = off.client()
        assert c.req("GET", "/catalog")[0] == 404
        assert "/catalog" not in c.req("GET", "/")[1]  # no dangling links when disabled
    finally:
        off.close()
    assert (
        env.client().req("GET", "/")[0] == 303
    )  # no home screen: on to the first screen


def test_every_post_requires_csrf_and_changes_nothing_without_it(env: Env) -> None:
    c = env.client()
    env.register(c)
    c.post("/clients/create", client_id="muse", name="Muse")
    posts = [
        "/catalog/register",
        "/catalog/netbox/preview",
        "/catalog/netbox/refresh",
        "/catalog/netbox/approve",
        "/catalog/netbox/unpublish",
        "/clients/create",
        "/clients/muse/token",
        "/clients/muse/revoke",
        "/clients/muse/enable",
        "/clients/muse/disable",
        "/clients/muse/rule-add",
        "/clients/muse/rule-remove",
    ]
    before = (
        env.auth.list_clients(),
        env.auth.list_tokens("muse"),
        env.auth.rules(),
        env.events[:],
    )
    for path in posts:
        assert c.req("POST", path, {"x": "1"})[0] == 403, path
        assert c.req("POST", path, {"csrf": "forged"})[0] == 403, path
    assert (
        env.auth.list_clients(),
        env.auth.list_tokens("muse"),
        env.auth.rules(),
        env.events,
    ) == before


def test_candidates_registration_and_errors(env: Env) -> None:
    c = env.client()
    status, body = c.req("GET", "/catalog")
    assert status == 200
    assert "unregistered" in body and "Register" in body
    assert "remote" in body  # external servers are candidates too
    env.reader.cfg["local"]["services"]["bad"] = {
        "labels": {
            **LABELS,
            "ritsu.mcp.name": "bad",
            "ritsu.mcp.upstream": "ftp://<b>x</b>",
        }
    }
    body = c.req("GET", "/catalog")[1]
    assert "invalid" in body and "<b>x</b>" not in body  # reasons are escaped
    assert c.post("/catalog/register", stack="local", service="mcp")[0] == 303
    assert env.registry.registrations() == {
        "netbox": {"stack": "local", "service": "mcp"}
    }
    assert (
        c.post("/catalog/register", stack="local", service="mcp")[0] == 400
    )  # already registered
    assert c.post("/catalog/register", stack="local", service="nope")[0] == 400
    assert c.post("/catalog/register", stack="@external", service="remote")[0] == 303
    assert {"netbox", "remote"} == set(env.registry.registrations())
    ev = next(
        e
        for e in env.events
        if e["event"] == "server_registered" and e["server"] == "netbox"
    )
    assert ev["actor"] == "admin"
    env.fetcher.fail = True
    env.reader.cfg["local"]["services"]["mcp2"] = {
        "labels": {**LABELS, "ritsu.mcp.name": "other"}
    }
    assert (
        c.post("/catalog/register", stack="local", service="mcp2")[0] == 400
    )  # upstream unreachable
    assert "other" not in env.registry.registrations()


def test_tools_start_unpublished_and_are_toggled_one_by_one(env: Env) -> None:
    c = env.client()
    env.register(c)
    status, body = c.req("GET", "/catalog/netbox")
    assert status == 200
    assert body.count("Disabled") == 2 and "Enabled" not in body
    assert "eff-read" in body and "eff-unknown" in body  # Read / UNKNOWN (undeclared)
    for gone in (
        "<th>state</th>",
        "<th>hash</th>",
        "Approve the selected",
        "approve</label>",
    ):
        assert gone not in body
    assert ">Preview</button>" in body and ">Refresh</button>" in body
    assert (
        "<script>x</script>" not in body and "&lt;script&gt;" in body
    )  # description escaped
    assert c.post("/catalog/netbox/approve")[0] == 400  # nothing selected
    assert (
        c.post("/catalog/netbox/approve", **{"tool:ghost": "1"})[0] == 400
    )  # not in the catalog
    assert c.post("/catalog/netbox/approve", **{"tool:read": "1"})[0] == 303  # Enable
    snap = env.registry.get("netbox")
    assert snap is not None and env.auth.pending_tools(snap) == ["write"]
    body = c.req("GET", "/catalog/netbox")[1]
    assert body.count("Enabled") == 1 and body.count("Disabled") == 1
    assert c.post("/catalog/netbox/unpublish", tool="read")[0] == 303  # Disable
    assert env.auth.pending_tools(snap) == ["read", "write"]
    assert any(e["event"] == "tools_approved" and e["count"] == 1 for e in env.events)
    assert any(
        e["event"] == "tool_unpublished" and e["tool"] == "read" for e in env.events
    )


def test_effect_label_distinguishes_read_write_and_undeclared() -> None:
    from types import SimpleNamespace

    from src.admin.web.catalog_ui import effect_label

    assert effect_label(SimpleNamespace(annotations={"readOnlyHint": True})) == (
        "Read",
        "read",
    )
    assert effect_label(SimpleNamespace(annotations={"readOnlyHint": False})) == (
        "Write",
        "write",
    )
    assert effect_label(SimpleNamespace(annotations={})) == ("UNKNOWN", "unknown")
    assert effect_label(SimpleNamespace(annotations={"readOnlyHint": "yes"})) == (
        "UNKNOWN",
        "unknown",
    )


def test_preview_shows_the_live_answer_and_saves_nothing(env: Env) -> None:
    c = env.client()
    env.register(c)
    env.auth.approve_tools(env.registry.get("netbox"))  # type: ignore[arg-type]
    stored = env.registry.get("netbox")
    env.fetcher.tools = [
        tool("read", "reads <b>CHANGED</b>", {"readOnlyHint": True}),
        tool("write", "writes"),
        tool("brand_new", "added upstream"),
    ]
    status, body = c.post("/catalog/netbox/preview")
    assert status == 200 and "Nothing was saved" in body
    assert (
        "brand_new" in body
        and ">new<" in body
        and ">changed<" in body
        and ">unchanged<" in body
    )
    assert "<b>CHANGED</b>" not in body  # live text is escaped
    assert env.registry.get("netbox") == stored  # the catalog is untouched
    assert stored is not None
    assert env.auth.pending_tools(stored) == []  # nothing published or unpublished
    env.fetcher.fail = True
    status, body = c.post("/catalog/netbox/preview")
    assert status == 502 and "unreachable" in body


def test_refresh_updates_the_catalog_but_new_and_changed_tools_stay_unpublished(
    env: Env,
) -> None:
    c = env.client()
    env.register(c)
    old = env.registry.get("netbox")
    env.auth.approve_tools(old)  # type: ignore[arg-type]
    env.fetcher.tools = [
        tool("read", "reads (changed)", {"readOnlyHint": True}),
        tool("write", "writes"),
        tool("extra", "new tool"),
    ]
    status, body = c.post("/catalog/netbox/refresh")
    assert status == 200 and "stay unpublished" in body
    new = env.registry.get("netbox")
    assert new is not None and new.hash != old.hash  # type: ignore[union-attr]
    assert env.auth.pending_tools(new) == [
        "extra",
        "read",
    ]  # changed + added; "write" stays published
    env.fetcher.fail = True
    status, body = c.post("/catalog/netbox/refresh")
    assert status == 502 and "unchanged" in body
    assert env.registry.get("netbox") == new  # a failed refresh keeps the catalog


def test_clients_tokens_are_shown_once_and_revocation_is_immediate(env: Env) -> None:
    c = env.client()
    assert c.post("/clients/create", client_id="Bad Id", name="x")[0] == 400
    assert c.post("/clients/create", client_id="muse", name="Muse <i>")[0] == 303
    assert c.post("/clients/create", client_id="muse", name="dup")[0] == 400
    page = c.req("GET", "/clients/muse")[1]
    assert "Muse &lt;i&gt;" in page and "Muse <i>" not in page
    status, body = c.post("/clients/muse/token")
    assert status == 200 and "shown only once" in body
    token = re.search(r"<pre>(ritsu_[0-9a-f]{12}_[A-Za-z0-9_-]{43})</pre>", body)
    assert token
    actor = env.auth.authenticate(token.group(1))
    assert actor is not None and actor.client_id == "muse"
    for path in ("/clients/muse", "/clients", "/catalog"):
        assert token.group(1) not in c.req("GET", path)[1]  # never shown again
    assert token.group(1) not in json.dumps(env.events)  # nor audited
    ev = next(e for e in env.events if e["event"] == "token_issued")
    assert ev["token_id"] == actor.token_id and ev["actor"] == "admin"
    assert c.post("/clients/muse/token")[0] == 200
    assert c.post("/clients/muse/token")[0] == 409  # at most two active tokens
    assert c.post("/clients/muse/revoke", token_id="ffffffffffff")[0] == 404
    assert c.post("/clients/muse/revoke", token_id=actor.token_id)[0] == 303
    assert env.auth.authenticate(token.group(1)) is None  # effective immediately
    assert c.post("/clients/muse/token", expires_at="tomorrow")[0] == 400
    assert c.post("/clients/muse/token", expires_at="2030-01-01T00:00:00Z")[0] == 200
    assert env.auth.list_tokens("muse")[-1]["expires_at"] == "2030-01-01T00:00:00Z"
    assert c.req("GET", "/clients/nobody")[0] == 404


def test_disabling_a_client_stops_its_tokens(env: Env) -> None:
    c = env.client()
    c.post("/clients/create", client_id="muse", name="Muse")
    token = re.search(
        r"(ritsu_[0-9a-f]{12}_[A-Za-z0-9_-]{43})", c.post("/clients/muse/token")[1]
    )
    assert token and env.auth.authenticate(token.group(1)) is not None
    assert c.post("/clients/muse/disable")[0] == 303
    assert env.auth.authenticate(token.group(1)) is None
    assert c.post("/clients/muse/enable")[0] == 303
    assert env.auth.authenticate(token.group(1)) is not None


class _FormNesting(HTMLParser):
    """Finds <form> inside <form>: browsers drop the inner start tag, so the inner buttons
    submit the OUTER form and the first </form> closes it (the top row's button broke)."""

    def __init__(self) -> None:
        super().__init__()
        self.depth = 0
        self.nested = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "form":
            self.nested += self.depth > 0
            self.depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self.depth -= 1


def test_the_nesting_check_catches_the_old_markup() -> None:
    parser = _FormNesting()
    parser.feed(
        "<form><table><tr><td><form><button>x</button></form></td></tr></table></form>"
    )
    assert parser.nested == 1


def assert_no_nested_forms(page: str) -> None:
    parser = _FormNesting()
    parser.feed(page)
    assert parser.nested == 0 and parser.depth == 0


def test_no_page_nests_forms_and_the_top_published_tool_can_be_unpublished(
    env: Env,
) -> None:
    c = env.client()
    env.register(c)
    assert c.post("/catalog/netbox/approve", **{"tool:read": "1"})[0] == 303
    c.post("/clients/create", client_id="muse", name="Muse")
    for path in ("/catalog", "/catalog/netbox", "/clients", "/clients/muse"):
        assert_no_nested_forms(c.req("GET", path)[1])
    # mixed state: one enabled (first row) and one disabled; no outer form wraps the table
    body = c.req("GET", "/catalog/netbox")[1]
    assert "form=approve" not in body
    assert body.index("Enabled") < body.index("Disabled")
    assert c.post("/catalog/netbox/unpublish", tool="read")[0] == 303


def test_rules_are_validated_scoped_to_the_client_and_decide_access(env: Env) -> None:
    c = env.client()
    env.register(c)
    snap = env.registry.get("netbox")
    assert snap is not None
    c.post("/clients/create", client_id="muse", name="Muse")
    c.post("/clients/create", client_id="other", name="Other")
    env.auth.approve_tools(snap)
    assert (
        c.post("/clients/muse/rule-add", server="netbox", tool="*", effect="allow")[0]
        == 303
    )
    assert (
        c.post("/clients/muse/rule-add", server="netbox", tool="write", effect="deny")[
            0
        ]
        == 303
    )
    assert (
        c.post("/clients/muse/rule-add", server="netbox", tool="typo", effect="allow")[
            0
        ]
        == 400
    )
    assert (
        c.post("/clients/muse/rule-add", server="ghost", tool="*", effect="allow")[0]
        == 400
    )
    assert (
        c.post(
            "/clients/muse/rule-add", server="netbox", tool="*", effect="needs_approval"
        )[0]
        == 400
    )
    from src.client_auth.service import Actor

    actor = Actor("muse", "t")
    assert env.auth.authorize(actor, "netbox", "read", snap).allow
    assert not env.auth.authorize(actor, "netbox", "write", snap).allow  # deny wins
    body = c.req("GET", "/clients/muse")[1]
    assert "deny" in body and "allow" in body
    rule_id = env.auth.rules("muse")[0].id
    assert (
        c.post("/clients/other/rule-remove", rule_id=str(rule_id))[0] == 404
    )  # not its rule
    assert c.post("/clients/muse/rule-remove", rule_id="abc")[0] == 400
    assert c.post("/clients/muse/rule-remove", rule_id=str(rule_id))[0] == 303
    assert not env.auth.authorize(actor, "netbox", "read", snap).allow  # no allow left
    kinds = [e["event"] for e in env.events]
    assert kinds.count("rule_added") == 2 and "rule_removed" in kinds


def test_status_page_states(env: Env, tmp_path: Path) -> None:
    c = env.client()
    assert "unavailable" in c.req("GET", "/status")[1]  # nothing written yet
    doc = {
        "generated_at": env.clock.t,
        "upstreams": {
            "net<b>box": {
                "in_flight": 1,
                "last_ok": env.clock.t - 30,
                "last_error": None,
                "last_error_kind": "timeout",
                "consecutive_failures": 2,
            }
        },
    }
    env.status_file.write_text(json.dumps(doc))
    status, body = c.req("GET", "/status")
    assert status == 200 and "net&lt;b&gt;box" in body and "net<b>box" not in body
    assert "timeout" in body and "30s ago" in body and "STALE" not in body
    env.clock.t += 120
    assert "STALE" in c.req("GET", "/status")[1]
    env.status_file.write_text("not json")
    assert "unavailable" in c.req("GET", "/status")[1]
    none = Env(tmp_path / "nostatus", status=False)
    try:
        assert "no status file is configured" in none.client().req("GET", "/status")[1]
    finally:
        none.close()


def test_unknown_servers_and_odd_paths_are_404(env: Env) -> None:
    c = env.client()
    for path in (
        "/catalog/ghost",
        "/catalog/Bad Name",
        "/catalog/..%2fx",
        "/clients/ghost/token",
        "/catalog/netbox/nope",
        "/status/extra",
    ):
        assert c.req("GET", path.replace(" ", "%20"))[0] in (404, 405), path
    assert c.post("/catalog/ghost/approve", **{"tool:x": "1"})[0] == 404
    assert c.post("/clients/ghost/token")[0] == 404


def test_wiring_builds_the_screens_only_when_configured(tmp_path: Path) -> None:
    base: dict[str, Any] = {
        "binds": (("127.0.0.1", 0),),
        "allowed_hosts": frozenset({HOST}),
        "allowed_cidrs": (ipaddress.ip_network("127.0.0.0/8"),),
        "credentials_file": tmp_path / "c.json",
        "audit_dir": tmp_path / "a",
    }
    assert build_catalog_ui(WebConfig(**base), lambda e: None) is None
    cfg = WebConfig(
        **base,
        stacks_root=tmp_path / "stacks",
        managed_stacks=("local",),
        helper_socket=tmp_path / "h.sock",
        state_dir=tmp_path / "state",
        auth_db=tmp_path / "auth.sqlite3",
        gateway_status_file=tmp_path / "status.json",
    )
    assert isinstance(build_catalog_ui(cfg, lambda e: None), CatalogUI)


def test_a_lost_catalog_can_be_rebuilt_from_the_ui(env: Env) -> None:
    """Found on the acceptance VM: after catalog.json was deleted the registered server vanished
    from the UI and every route answered 404, so there was no way back except the library."""
    c = env.client()
    env.register(c)
    before = env.registry.get("netbox")
    assert before is not None
    env.auth.approve_tools(before, ["read"])  # an approval made earlier
    env.registry.clear_catalog()  # the cache is lost

    body = c.req("GET", "/catalog")[1]
    assert (
        "catalog missing" in body and "/catalog/netbox/refresh" in body
    )  # still listed, with a way back
    status, page = c.req("GET", "/catalog/netbox")
    assert (
        status == 200
        and "catalog for this server is missing" in page
        and "Rebuild" in page
    )
    for action in (
        "approve",
        "preview",
        "unpublish",
    ):  # nothing else applies without a catalog
        assert (
            c.post(f"/catalog/netbox/{action}", **{"tool:read": "1", "tool": "read"})[0]
            == 409
        )
    assert c.req("GET", "/catalog/ghost")[0] == 404  # unregistered is still 404

    status, page = c.post("/catalog/netbox/refresh")
    assert status == 200 and "rebuilt from the upstream" in page
    after = env.registry.get("netbox")
    assert (
        after is not None and after.hash == before.hash
    )  # the same content, rebuilt from the upstream
    assert env.auth.pending_tools(after) == [
        "write"
    ]  # the earlier approval still applies (matched by hash)
    assert "catalog missing" not in c.req("GET", "/catalog")[1]
    assert any(e["event"] == "catalog_refreshed" for e in env.events)

    env.registry.clear_catalog()  # and an upstream that is down leaves it missing, with a reason
    env.fetcher.fail = True
    status, page = c.post("/catalog/netbox/refresh")
    assert status == 502 and "unreachable" in page
    assert env.registry.get("netbox") is None


def test_actions_return_to_the_screen_they_came_from_and_show_the_new_row(
    env: Env,
) -> None:
    c = env.client()
    env.register(c)
    snap = env.registry.get("netbox")
    assert snap is not None
    assert c.post("/clients/create", client_id="muse", name="Muse")[0] == 303
    assert "muse" in c.req("GET", "/clients")[1]  # the new row, no "created" page
    env.auth.approve_tools(snap)
    assert (
        c.post("/clients/muse/rule-add", server="netbox", tool="read", effect="allow")[
            0
        ]
        == 303
    )
    page = c.req("GET", "/clients/muse")[1]
    assert "<td>read</td><td>allow</td>" in page
    rule = env.auth.rules("muse")[0]
    assert c.post("/clients/muse/rule-remove", rule_id=str(rule.id))[0] == 303
    assert env.auth.rules("muse") == []
    assert c.post("/clients/muse/disable")[0] == 303
    assert "DISABLED" in c.req("GET", "/clients/muse")[1]
    # the token is the one result that must be shown (once)
    status, body = c.post("/clients/muse/token")
    assert status == 200 and "shown only once" in body


def test_clients_have_no_kind_and_can_be_deleted_with_a_confirmation(env: Env) -> None:
    c = env.client()
    env.register(c)
    snap = env.registry.get("netbox")
    assert snap is not None
    c.post("/clients/create", client_id="muse", name="Muse")
    body = c.req("GET", "/clients")[1]
    assert "<th>kind</th>" not in body and "kind <input" not in body
    assert "kind" not in c.req("GET", "/clients/muse")[1].replace("kind of", "")
    env.auth.approve_tools(snap)
    c.post("/clients/muse/rule-add", server="netbox", tool="read", effect="allow")
    token = c.post("/clients/muse/token")[1]
    plain = re.search(r"ritsu_[0-9a-f]{12}_[A-Za-z0-9_-]{43}", token)
    assert plain and env.auth.authenticate(plain.group(0)) is not None
    # the first request only asks; nothing is removed yet
    status, ask = c.post("/clients/muse/delete")
    assert status == 200 and "cannot be undone" in ask and env.auth.list_clients()
    assert c.post("/clients/muse/delete", confirm="1")[0] == 303
    assert env.auth.list_clients() == [] and env.auth.rules() == []
    assert env.auth.authenticate(plain.group(0)) is None  # its token died with it
    assert any(
        e["event"] == "client_deleted" and e["client_id"] == "muse" for e in env.events
    )
    assert c.req("GET", "/clients/muse")[0] == 404
    assert c.post("/clients/muse/delete", confirm="1")[0] == 404


def test_navigation_has_home_and_only_the_enabled_screens(env: Env) -> None:
    c = env.client()
    _, page = c.req("GET", "/catalog")
    for label in ("Catalog", "Clients", "Status"):
        assert f">{label}</a>" in page
    assert ">Home</a>" not in page
    assert ">Stacks</a>" not in page  # this setup has no stack screens
    assert "aria-current=page>Catalog" in page
    # the old text line of links is gone
    assert "<p><a href='/catalog'>catalog</a> |" not in page


def test_login_is_a_centered_panel(env: Env) -> None:
    status, page = Client(env.port).req("GET", "/login")
    assert status == 200 and "class=center" in page and "class='panel login'" in page
    assert "RITSU Console" in page


def test_the_server_page_says_when_the_client_id_is_sent_to_the_upstream(
    env: Env,
) -> None:
    c = env.client()
    env.register(c)
    assert "X-Ritsu-Client" not in c.req("GET", "/catalog/netbox")[1]
    path = env.tmp / "state" / "catalog.json"
    cat = json.loads(path.read_text())
    cat["netbox"]["identity"] = "header"
    path.write_text(json.dumps(cat))
    assert "X-Ritsu-Client" in c.req("GET", "/catalog/netbox")[1]
