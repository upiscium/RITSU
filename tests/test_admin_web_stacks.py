"""Stack screens of the admin web (#24 PR6a): rendering, CSRF, secrets, edit/update flow."""

from __future__ import annotations

import http.client
import json
import re
import secrets
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from src.admin import envfile
from src.admin.editor import ComposeError, StackEditor
from src.admin.stacks import ManagedStacks
from src.admin.update import Updater
from src.admin.web.auth import CredentialStore
from src.admin.web.config import WebConfig
from src.admin.web.server import AdminWeb
from src.admin.web.stacks_ui import StacksUI
from src.admin.web.wiring import build_stacks_ui

HOST = "admin.test"
PASSWORD = "pw-" + secrets.token_hex(8)
SECRET = "sec-" + secrets.token_hex(8)
NEW_SECRET = "sec-" + secrets.token_hex(8)
# Unique and long enough that they cannot occur by chance inside the random tokens on a page.
NAME_VALUE = "name-" + secrets.token_hex(8)
EXTRA_VALUE = "extra-" + secrets.token_hex(8)
OLD = "sha256:" + "a" * 64
COMPOSE = {"services": {"app": {"image": "x<script>alert(1)</script>"}}}


class Runner:
    def config(
        self,
        stack_dir: Path,
        compose_file: Path,
        env_file: Path | None,
        *,
        interpolate: bool,
    ) -> dict[str, Any]:
        text = compose_file.read_text()
        env = (
            envfile.values(envfile.parse_env(env_file.read_text())) if env_file else {}
        )
        for k, v in env.items():
            text = text.replace("${" + k + "}", v)
        try:
            return json.loads(text)  # type: ignore[no-any-return]
        except ValueError:
            raise ComposeError(
                f"yaml: syntax error near {env.get('API_TOKEN', '')}"
            ) from None


class Ops:
    """Stands in for the helper client (status, logs and the updater's operations)."""

    def __init__(self) -> None:
        self.health = "healthy"
        self.log_text = (
            f"started\nconnecting with token {SECRET}\n<img src=x onerror=alert(1)>\n"
        )
        self.fail: dict[str, str] = {}
        self.calls: list[str] = []
        self.phase = "before"

    def ps(self, stack: str) -> list[dict[str, Any]]:
        h = self.health if self.phase == "updated" else "healthy"
        return [
            {
                "Service": "app",
                "Name": f"{stack}-app-1",
                "State": "running",
                "Health": h,
            }
        ]

    def images(self, stack: str) -> list[dict[str, Any]]:
        return [{"ContainerName": f"{stack}-app-1", "ID": OLD}]

    def stats(self, stack: str) -> list[dict[str, Any]]:
        self.calls.append("stats")
        return [
            {
                "Service": "app",
                "CPUPerc": "1.25%",
                "MemUsage": "40MiB / 1GiB",
                "MemPerc": "3.91%",
            },
            {
                "Service": "db",
                "CPUPerc": "0.75%",
                "MemUsage": "60MiB / 1GiB",
                "MemPerc": "5.86%",
            },
        ]

    def stop(self, stack: str, services: list[str] | None = None) -> str:
        return self._lifecycle("stop")

    def restart(self, stack: str, services: list[str] | None = None) -> str:
        return self._lifecycle("restart")

    def down(self, stack: str) -> str:
        return self._lifecycle("down")

    def _lifecycle(self, op: str) -> str:
        self.calls.append(f"lifecycle:{op}")
        if op in self.fail:
            raise ComposeError(self.fail[op])
        return ""

    def logs(self, stack: str, service: str | None = None, tail: int = 200) -> str:
        self.calls.append(f"logs:{service}:{tail}")
        if "logs" in self.fail:
            raise ComposeError(self.fail["logs"])
        return self.log_text

    def pull(self, stack: str, services: list[str] | None = None) -> str:
        self.calls.append("pull")
        if "pull" in self.fail:
            raise ComposeError(self.fail["pull"])
        return ""

    def build(self, stack: str, services: list[str] | None = None) -> str:
        return ""

    def up(
        self,
        stack: str,
        services: list[str] | None = None,
        override_file: str | None = None,
    ) -> str:
        self.calls.append("up-override" if override_file else "up")
        self.phase = "rolledback" if override_file else "updated"
        return ""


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
    ) -> tuple[int, str, dict[str, str]]:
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
                value = rest.split(";")[0]
                if "Max-Age=0" in v:
                    self.jar.pop(name, None)
                else:
                    self.jar[name] = value
        out = (r.status, text, {k.lower(): v for k, v in r.getheaders()})
        conn.close()
        return out

    def login(self, user: str = "admin") -> None:
        _, page, _ = self.req("GET", "/login")
        token = re.search(r"name=csrf value='([^']+)'", page)
        assert token
        status, _, _ = self.req(
            "POST",
            "/login",
            {"csrf": token.group(1), "user": user, "password": PASSWORD},
        )
        assert status == 303

    def csrf(self, path: str = "/stacks/netbox") -> str:
        _, page, _ = self.req("GET", path)
        m = re.search(r"name=csrf value='([^']+)'", page)
        assert m
        return m.group(1)


class Env:
    def __init__(self, tmp: Path, with_ui: bool = True) -> None:
        root = tmp / "stacks"
        for name in ("netbox", "obsidian"):
            d = root / name
            d.mkdir(parents=True)
            (d / "compose.yml").write_text(json.dumps(COMPOSE))
            (d / ".env").write_text(f"NAME=nb\nAPI_TOKEN={SECRET}\n")
        (root / "unmanaged").mkdir()
        self.root, self.clock = root, Clock()
        self.events: list[dict[str, Any]] = []
        self.ops = Ops()
        stacks = ManagedStacks(root, ["netbox", "obsidian"])
        editor = StackEditor(stacks, Runner(), self.events.append)  # type: ignore[arg-type]
        self.updates: list[str] = []
        updater = Updater(
            stacks,
            self.ops,
            lambda s: {"netbox-mcp": None},
            self.events.append,  # type: ignore[arg-type]
            pending_tools=lambda server: ["<b>new</b>"],
            health_timeout=0,
            sleep=lambda s: None,
        )
        ui = (
            StacksUI(stacks, editor, updater, self.ops, self.clock, self.events.append)
            if with_ui
            else None
        )  # type: ignore[arg-type]
        self.ui = ui
        cfg = WebConfig(
            binds=(("127.0.0.1", 0),),
            allowed_hosts=frozenset({HOST}),
            allowed_cidrs=(__import__("ipaddress").ip_network("127.0.0.0/8"),),
            credentials_file=tmp / "creds.json",
            audit_dir=tmp / "audit",
            scrypt_n=16,
        )
        creds = CredentialStore(cfg.credentials_file, 16)
        creds.set_password("admin", PASSWORD)
        creds.set_password("other", PASSWORD)
        self.web = AdminWeb(cfg, creds, lambda e: None, stacks.list, self.clock, ui)
        self.servers = self.web.make_servers()
        for s in self.servers:
            threading.Thread(target=s.serve_forever, daemon=True).start()
        self.port = self.servers[0].server_address[1]

    def client(self, user: str = "admin") -> Client:
        c = Client(self.port)
        c.login(user)
        return c

    def read(self, stack: str, name: str) -> str:
        return (self.root / stack / name).read_text()

    def close(self) -> None:
        for s in self.servers:
            s.shutdown()
            s.server_close()


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    e = Env(tmp_path)
    yield e
    e.close()


def form_for(c: Client, **extra: str) -> dict[str, str]:
    return {"csrf": c.csrf(), **extra}


def test_screens_require_a_session_and_the_ui_can_be_disabled(
    env: Env, tmp_path: Path
) -> None:
    anon = Client(env.port)
    for path in ("/stacks", "/stacks/netbox", "/stacks/netbox/logs"):
        assert anon.req("GET", path)[0] == 303
    assert anon.req("POST", "/stacks/netbox/update", {"csrf": "x"})[0] == 303
    off = Env(tmp_path / "off", with_ui=False)
    try:
        assert off.client().req("GET", "/stacks")[0] == 404
    finally:
        off.close()


def test_listing_and_unmanaged_or_odd_stack_names(env: Env) -> None:
    c = env.client()
    status, body, _ = c.req("GET", "/stacks")
    assert status == 200 and "/stacks/netbox" in body and "/stacks/obsidian" in body
    assert "unmanaged" not in body
    assert (
        c.req("GET", "/")[0] == 303
    )  # there is no home screen: "/" leads to the stacks
    for path in (
        "/stacks/unmanaged",
        "/stacks/..%2fetc",
        "/stacks/Bad Name",
        "/stacks/netbox/nope",
    ):
        assert c.req("GET", path.replace(" ", "%20"))[0] == 404
    assert c.req("POST", "/stacks")[0] in (403, 405)


def test_detail_never_renders_secret_values_and_escapes_everything(env: Env) -> None:
    c = env.client()
    status, body, _ = c.req("GET", "/stacks/netbox")
    assert status == 200
    assert SECRET not in body and envfile.MASK in body  # secret masked in the form
    assert "value='nb'" in body  # non-secret values are shown
    assert "<script>alert(1)</script>" not in body  # compose text is escaped
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "running" in body and "healthy" in body  # status table
    assert (
        env.read("netbox", ".env").count(SECRET) == 1
    )  # (and the file itself is intact)


def test_every_post_requires_the_csrf_token(env: Env) -> None:
    c = env.client()
    good = c.csrf()
    posts = ["propose", "apply", "rollback", "update"]
    before = (env.read("netbox", ".env"), list(env.ops.calls))
    for action in posts:
        path = f"/stacks/netbox/{action}"
        assert c.req("POST", path, {"x": "1"})[0] == 403  # missing
        assert c.req("POST", path, {"csrf": "forged"})[0] == 403  # wrong
    assert (env.read("netbox", ".env"), env.ops.calls) == before  # nothing ran
    assert c.req("POST", "/stacks/netbox/update", {"csrf": good})[0] == 200


def test_propose_shows_names_only_and_apply_persists_with_a_single_use_proposal(
    env: Env,
) -> None:
    c = env.client()
    status, body, _ = c.req(
        "POST",
        "/stacks/netbox/propose",
        form_for(
            c,
            compose_text=json.dumps(COMPOSE),
            **{"env:NAME": NAME_VALUE, "env:API_TOKEN": NEW_SECRET},
            new_key="EXTRA_KEY",
            new_value=EXTRA_VALUE,
        ),
    )
    assert status == 200 and "Validated" in body
    assert "API_TOKEN" in body and "EXTRA_KEY" in body and "NAME" in body  # names only
    for value in (SECRET, NEW_SECRET, EXTRA_VALUE, NAME_VALUE):
        assert value not in body  # never echoed back
    pid = re.search(r"name=proposal value='([^']+)'", body)
    assert pid
    status, applied, _ = c.req(
        "POST", "/stacks/netbox/apply", form_for(c, proposal=pid.group(1))
    )
    assert status == 303 and applied == ""
    on_disk = env.read("netbox", ".env")
    assert (
        f"API_TOKEN={NEW_SECRET}" in on_disk
        and f"NAME={NAME_VALUE}" in on_disk
        and f"EXTRA_KEY={EXTRA_VALUE}" in on_disk
    )
    assert (
        c.req("POST", "/stacks/netbox/apply", form_for(c, proposal=pid.group(1)))[0]
        == 400
    )  # single use
    ev = next(e for e in env.events if e["event"] == "stack_edit_applied")
    assert ev["actor"] == "admin" and ev["changed_keys"] == [
        "API_TOKEN",
        "EXTRA_KEY",
        "NAME",
    ]
    assert NEW_SECRET not in json.dumps(env.events) and SECRET not in json.dumps(
        env.events
    )


def test_the_mask_means_unchanged_and_delete_removes(env: Env) -> None:
    c = env.client()
    form = form_for(
        c, **{"env:NAME": "nb", "env:API_TOKEN": envfile.MASK, "del:NAME": "1"}
    )
    _, body, _ = c.req("POST", "/stacks/netbox/propose", form)
    pid = re.search(r"name=proposal value='([^']+)'", body)
    assert pid
    # only NAME is reported as changed: the masked secret was left as it was
    assert ".env keys changed (names only): NAME<" in body
    c.req("POST", "/stacks/netbox/apply", form_for(c, proposal=pid.group(1)))
    on_disk = env.read("netbox", ".env")
    assert (
        "NAME" not in on_disk and f"API_TOKEN={SECRET}" in on_disk
    )  # secret kept, NAME gone


def test_invalid_or_policy_violating_changes_change_nothing(env: Env) -> None:
    c = env.client()
    before = (env.read("netbox", "compose.yml"), env.read("netbox", ".env"))
    _, body, _ = c.req(
        "POST", "/stacks/netbox/propose", form_for(c, compose_text="{ not yaml")
    )
    assert "Not applied" in body and "proposal" not in body
    assert SECRET not in body  # the tool error contained the secret and was scrubbed
    priv = json.dumps({"services": {"app": {"image": "x", "privileged": True}}})
    _, body, _ = c.req("POST", "/stacks/netbox/propose", form_for(c, compose_text=priv))
    assert "Not applied" in body and "privileged" in body
    _, body, _ = c.req(
        "POST", "/stacks/netbox/propose", form_for(c, new_key="bad key", new_value="1")
    )
    assert "Not applied" in body
    assert (env.read("netbox", "compose.yml"), env.read("netbox", ".env")) == before


def test_proposals_are_bound_to_user_stack_and_time_and_detect_stale_files(
    env: Env,
) -> None:
    admin, other = env.client(), env.client("other")

    def propose(c: Client, stack: str = "netbox") -> str:
        _, body, _ = c.req(
            "POST",
            f"/stacks/{stack}/propose",
            {"csrf": c.csrf(f"/stacks/{stack}"), "env:NAME": "z"},
        )
        m = re.search(r"name=proposal value='([^']+)'", body)
        assert m
        return m.group(1)

    pid = propose(admin)
    assert (
        other.req(
            "POST", "/stacks/netbox/apply", {"csrf": other.csrf(), "proposal": pid}
        )[0]
        == 400
    )  # another user
    pid = propose(admin)
    assert (
        admin.req(
            "POST",
            "/stacks/obsidian/apply",
            {"csrf": admin.csrf("/stacks/obsidian"), "proposal": pid},
        )[0]
        == 400
    )  # wrong stack
    pid = propose(admin)
    env.clock.t += 601
    assert (
        admin.req("POST", "/stacks/netbox/apply", form_for(admin, proposal=pid))[0]
        == 400
    )  # expired
    pid = propose(admin)
    (env.root / "netbox" / ".env").write_text("NAME=changed-elsewhere\n")
    assert (
        admin.req("POST", "/stacks/netbox/apply", form_for(admin, proposal=pid))[0]
        == 409
    )  # stale
    assert env.read("netbox", ".env") == "NAME=changed-elsewhere\n"


def test_rollback_restores_a_version(env: Env) -> None:
    c = env.client()
    original = env.read("netbox", ".env")
    _, body, _ = c.req(
        "POST", "/stacks/netbox/propose", form_for(c, **{"env:NAME": "changed"})
    )
    pid = re.search(r"name=proposal value='([^']+)'", body)
    assert pid
    c.req("POST", "/stacks/netbox/apply", form_for(c, proposal=pid.group(1)))
    _, detail, _ = c.req("GET", "/stacks/netbox")
    version = re.search(r"name=version value='([^']+)'", detail)
    assert version and "Roll back" in detail
    status, body, _ = c.req(
        "POST", "/stacks/netbox/rollback", form_for(c, version=version.group(1))
    )
    assert status == 303  # back to the stack, no result page
    assert "Rolled back: done" in c.req("GET", "/stacks/netbox?done=rolled-back")[1]
    assert env.read("netbox", ".env") == original
    assert (
        c.req("POST", "/stacks/netbox/rollback", form_for(c, version="no-such"))[0]
        == 400
    )


def test_logs_are_scrubbed_escaped_and_bounded(env: Env) -> None:
    c = env.client()
    status, body, _ = c.req("GET", "/stacks/netbox/logs?service=app&tail=50")
    assert status == 200 and "logs:app:50" in env.ops.calls
    assert SECRET not in body and envfile.MASK in body  # secret scrubbed from the log
    assert "<img src=x onerror" not in body and "&lt;img" in body  # escaped
    for q in ("tail=0", "tail=1001", "tail=abc", "service=--privileged", "service=a;b"):
        assert c.req("GET", f"/stacks/netbox/logs?{q}")[0] == 400, q
    env.ops.fail["logs"] = "helper unavailable <b>x</b>"
    status, body, _ = c.req("GET", "/stacks/netbox/logs")
    assert "helper unavailable" in body and "<b>x</b>" not in body


def test_update_screen_shows_outcome_and_escapes_catalog_names(env: Env) -> None:
    c = env.client()
    status, body, _ = c.req("POST", "/stacks/netbox/update", form_for(c))
    assert (
        status == 200
        and "<b>ok</b>" in body
        and "pull, build, up, health, catalog_refresh" in body
    )
    assert "netbox-mcp" in body and "unpublished_tools" in body
    assert (
        "<b>new</b>" not in body and "&lt;b&gt;new&lt;/b&gt;" in body
    )  # tool names escaped
    assert [e["event"] for e in env.events] == ["update_started", "update_succeeded"]


def test_failed_update_reports_rollback_without_leaking_secrets(env: Env) -> None:
    c = env.client()
    env.ops.health = "unhealthy"
    _, body, _ = c.req("POST", "/stacks/netbox/update", form_for(c))
    assert "rolled_back" in body and "unhealthy" in body and "app" in body
    assert env.ops.calls.count("up-override") == 1
    env.ops.phase, env.ops.health = "before", "healthy"
    env.ops.fail["pull"] = f"unauthorized: {SECRET}"
    _, body, _ = c.req("POST", "/stacks/netbox/update", form_for(c))
    assert SECRET not in body and envfile.MASK in body
    assert SECRET not in json.dumps(env.events)


def test_oversized_forms_are_rejected(env: Env) -> None:
    c = env.client()
    huge = form_for(c, compose_text="x" * (600 * 1024))
    before = env.read("netbox", "compose.yml")
    try:
        status = c.req("POST", "/stacks/netbox/propose", huge)[0]
    except (BrokenPipeError, ConnectionResetError):
        # The server refuses without reading the whole body (it does not drain
        # unbounded input), so the client can be cut off while still sending.
        status = 400
    assert status == 400
    assert env.read("netbox", "compose.yml") == before


def test_wiring_builds_the_ui_only_when_configured(tmp_path: Path) -> None:
    import ipaddress

    base: dict[str, Any] = {
        "binds": (("127.0.0.1", 0),),
        "allowed_hosts": frozenset({HOST}),
        "allowed_cidrs": (ipaddress.ip_network("127.0.0.0/8"),),
        "credentials_file": tmp_path / "c.json",
        "audit_dir": tmp_path / "a",
    }
    assert build_stacks_ui(WebConfig(**base), lambda e: None) is None
    cfg = WebConfig(
        **base,
        stacks_root=tmp_path / "stacks",
        managed_stacks=("netbox",),
        helper_socket=tmp_path / "h.sock",
        state_dir=tmp_path / "state",
        auth_db=tmp_path / "auth.sqlite3",
        file_group=None,
    )
    ui = build_stacks_ui(cfg, lambda e: None)
    assert isinstance(ui, StacksUI)


# ---- cards, split view, lifecycle ------------------------------------------------------------


def test_the_list_opens_at_once_with_grey_tiles_and_asks_docker_for_nothing(
    env: Env,
) -> None:
    c = env.client()
    status, body, headers = c.req("GET", "/stacks")
    assert status == 200 and body.count("<a class=card ") == 2
    assert "href='/stacks/netbox'" in body and "href='/stacks/obsidian'" in body
    assert body.count("<a class=card data-state=loading") == 2 and "s-loading" in body
    assert "<script src='/assets/stacks.js'></script>" in body  # fills the tiles in
    assert "2 stacks" in body
    assert not env.ops.calls  # nothing was asked of docker to render the page
    assert "script-src 'self'" in headers["content-security-policy"]
    assert "connect-src 'self'" in headers["content-security-policy"]
    assert (
        "'unsafe-inline'"
        not in headers["content-security-policy"].split("style-src")[0]
    )
    assert "refresh" not in headers  # no page reloads: the script updates the tiles


def test_a_tile_gets_its_status_cpu_and_ram_from_its_own_endpoint(env: Env) -> None:
    c = env.client()
    status, body, headers = c.req("GET", "/stacks/netbox/card")
    assert status == 200 and headers["content-type"].startswith("application/json")
    card = json.loads(body)
    assert card["label"] == "running" and card["css"] == "running"
    assert card["cpu"] == {"text": "2.0%", "pct": 2.0}  # 1.25 + 0.75
    assert card["ram"]["text"] == "100.0 MiB (9.8%)"  # 40 + 60 MiB, 3.91 + 5.86 %
    assert abs(card["ram"]["pct"] - 9.77) < 0.01
    assert c.req("GET", "/stacks/unmanaged/card")[0] == 404


def test_a_stopped_stack_has_no_usage_and_no_stats_call(env: Env) -> None:
    env.ops.ps = lambda stack: []  # type: ignore[method-assign]
    c = env.client()
    card = json.loads(c.req("GET", "/stacks/netbox/card")[1])
    assert card["label"] == "stopped" and card["cpu"] is None and card["ram"] is None
    assert "stats" not in env.ops.calls


def test_an_unreachable_docker_marks_only_that_tile(env: Env) -> None:
    def broken(stack: str) -> list[dict[str, Any]]:
        raise ComposeError("helper unavailable")

    env.ops.ps = broken  # type: ignore[method-assign]
    card = json.loads(env.client().req("GET", "/stacks/netbox/card")[1])
    assert card["css"] == "unavailable" and card["cpu"] is None


def test_the_script_is_served_to_signed_in_users_only_and_never_inline(
    env: Env,
) -> None:
    anon = Client(env.port)
    assert anon.req("GET", "/assets/stacks.js")[0] == 303
    status, js, headers = env.client().req("GET", "/assets/stacks.js")
    assert status == 200 and headers["content-type"].startswith("text/javascript")
    assert "textContent" in js and "innerHTML" not in js  # nothing is written as HTML
    assert "eval(" not in js and "document.write" not in js


def test_detail_layout_status_buttons_editor_logs_and_versions_in_order(
    env: Env,
) -> None:
    c = env.client()
    status, body, headers = c.req("GET", "/stacks/netbox")
    assert status == 200
    order = [
        body.index("class='badge s-running'"),  # status, left of the buttons
        body.index("name=op value='up'"),
        body.index("name=op value='stop'"),
        body.index("name=op value='restart'"),
        body.index("name=compose_text"),  # editor below the buttons
        body.index("<iframe class=logs"),  # logs on the other side
        body.index("<h3>Versions</h3>"),  # versions under the logs
    ]
    assert order == sorted(order)
    assert "compose.yml" in body and ".env" in body  # both editable
    assert "name=op value='down'" not in body  # Start / Stop / Restart / Update only
    for text in (">Start<", ">Stop<", ">Restart<", ">Update<"):
        assert text in body
    for gone in (">Up<", ">Down<"):
        assert gone not in body
    assert "frame-src 'self'" in headers["content-security-policy"]
    assert "frame-ancestors 'none'" in headers["content-security-policy"]


def test_embedded_logs_are_frameable_by_this_origin_only_and_scrubbed(env: Env) -> None:
    c = env.client()
    status, body, headers = c.req("GET", "/stacks/netbox/logs?embed=1")
    assert status == 200
    assert SECRET not in body and "<img src=x" not in body  # scrubbed and escaped
    assert headers["x-frame-options"] == "SAMEORIGIN"
    assert "frame-ancestors 'self'" in headers["content-security-policy"]
    assert headers.get("refresh")
    # the plain logs page and every other screen still refuse framing
    _, _, plain = c.req("GET", "/stacks/netbox/logs")
    assert plain["x-frame-options"] == "DENY"
    # newest line first (no scripts to scroll to the bottom)
    env.ops.log_text = "first\nsecond\nthird\n"
    _, body, _ = c.req("GET", "/stacks/netbox/logs?embed=1")
    assert body.index("third") < body.index("second") < body.index("first")


@pytest.mark.parametrize("op", ["up", "stop", "restart"])
def test_lifecycle_buttons_run_the_operation_audit_it_and_return_to_the_detail(
    env: Env, op: str
) -> None:
    c = env.client()
    status, _, headers = c.req("POST", "/stacks/netbox/action", form_for(c, op=op))
    assert status == 303 and headers["location"] == f"/stacks/netbox?done={op}"
    assert f"lifecycle:{op}" in env.ops.calls or op == "up"
    event = env.events[-1]
    assert event["event"] == "stack_action" and event["result"] == f"{op}:ok"
    assert event["stack"] == "netbox" and event["actor"] == "admin"
    _, body, _ = c.req("GET", f"/stacks/netbox?done={op}")
    label = {"up": "Start", "stop": "Stop", "restart": "Restart"}[op]
    assert f"{label}: done" in body


def test_down_is_gone(env: Env) -> None:
    c = env.client()
    assert c.req("POST", "/stacks/netbox/action", form_for(c, op="down"))[0] == 400
    assert "lifecycle:down" not in env.ops.calls


def test_lifecycle_rejects_unknown_operations_missing_csrf_and_unmanaged_stacks(
    env: Env,
) -> None:
    c = env.client()
    assert c.req("POST", "/stacks/netbox/action", form_for(c, op="rm -rf"))[0] == 400
    assert c.req("POST", "/stacks/netbox/action", form_for(c, op="logs"))[0] == 400
    assert (
        c.req("POST", "/stacks/netbox/action", {"op": "stop"})[0] == 403
    )  # no CSRF token
    assert c.req("POST", "/stacks/unmanaged/action", form_for(c, op="stop"))[0] == 404
    assert not any(call.startswith("lifecycle") for call in env.ops.calls)


def test_a_failed_operation_is_reported_without_secrets_and_audited(env: Env) -> None:
    env.ops.fail["restart"] = f"restart failed: token {SECRET} boom"
    c = env.client()
    status, body, _ = c.req("POST", "/stacks/netbox/action", form_for(c, op="restart"))
    assert status == 200 and "restart failed" in body and SECRET not in body
    assert env.events[-1]["result"] == "restart:failed"
    assert SECRET not in json.dumps(env.events)


def test_a_busy_stack_refuses_the_operation(env: Env) -> None:
    from src.admin.locks import stack_lock

    c = env.client()
    with stack_lock(env.root / "netbox"):
        status, _, _ = c.req("POST", "/stacks/netbox/action", form_for(c, op="stop"))
    assert status == 409


def test_every_screen_uses_the_dark_theme(env: Env) -> None:
    c = env.client()
    anonymous = Client(env.port)
    _, login, _ = anonymous.req("GET", "/login")
    for page in (login, c.req("GET", "/stacks")[1], c.req("GET", "/stacks/netbox")[1]):
        assert "color-scheme:dark" in page
    _, logs, _ = c.req("GET", "/stacks/netbox/logs?embed=1")
    assert "color-scheme:dark" in logs  # the embedded pane too


def test_a_card_is_reused_for_a_few_seconds(env: Env) -> None:
    c = env.client()
    c.req("GET", "/stacks/netbox/card")
    first = env.ops.calls.count("stats")
    assert first == 1
    c.req("GET", "/stacks/netbox/card")
    c.req("GET", "/stacks/netbox/card")
    assert env.ops.calls.count("stats") == first  # served from the cache within the TTL
    env.clock.t += 60  # expired: shown at once, asked again in the background
    c.req("GET", "/stacks/netbox/card")
    assert env.ui is not None
    env.ui.wait_for_refreshes()
    assert env.ops.calls.count("stats") == first + 1


def test_an_expired_card_is_shown_at_once_while_docker_is_asked_in_the_background(
    env: Env,
) -> None:
    c = env.client()
    first = json.loads(c.req("GET", "/stacks/netbox/card")[1])
    gate = threading.Event()
    real_stats = env.ops.stats

    def slow_stats(stack: str) -> list[dict[str, Any]]:
        gate.wait(10)  # docker is slow now
        return real_stats(stack)

    env.ops.stats = slow_stats  # type: ignore[method-assign]
    env.clock.t += 60
    again = json.loads(
        c.req("GET", "/stacks/netbox/card")[1]
    )  # must not wait for docker
    assert again == first
    c.req("GET", "/stacks/netbox/card")  # still one refresh in flight, not two
    gate.set()
    assert env.ui is not None
    env.ui.wait_for_refreshes()
    assert env.ops.calls.count("stats") == 2


def test_a_card_older_than_the_stale_limit_waits_for_fresh_data(env: Env) -> None:
    c = env.client()
    c.req("GET", "/stacks/netbox/card")
    env.ops.health = "healthy"
    env.clock.t += 200  # older than the stale limit (the session is still valid)
    before = env.ops.calls.count("stats")
    c.req("GET", "/stacks/netbox/card")
    assert (
        env.ops.calls.count("stats") == before + 1
    )  # asked synchronously, no stale answer


def test_an_unreachable_docker_shows_up_in_the_background_refresh(env: Env) -> None:
    c = env.client()
    first = json.loads(c.req("GET", "/stacks/netbox/card")[1])
    assert first["css"] == "running"

    def down(stack: str) -> list[dict[str, Any]]:
        raise ComposeError("helper unavailable")

    env.ops.ps = down  # type: ignore[method-assign]
    env.clock.t += 60
    assert json.loads(c.req("GET", "/stacks/netbox/card")[1]) == first  # stale, at once
    assert env.ui is not None
    env.ui.wait_for_refreshes()
    assert json.loads(c.req("GET", "/stacks/netbox/card")[1])["css"] == "unavailable"


def test_the_collector_keeps_every_card_warm_so_no_request_asks_docker(
    env: Env,
) -> None:
    assert env.ui is not None
    stop = threading.Event()
    env.ui.collect_once()  # what one round of the collector does
    assert env.ops.calls.count("stats") == 2  # netbox and obsidian
    c = env.client()
    before = list(env.ops.calls)
    for name in ("netbox", "obsidian"):
        assert json.loads(c.req("GET", f"/stacks/{name}/card")[1])["css"] == "running"
    assert env.ops.calls == before  # served from the collected cards
    worker = env.ui.start_collector(interval=0.01, stop=stop)
    stop.set()
    worker.join(5)
    assert not worker.is_alive()


def test_an_operation_drops_the_cached_card_of_that_stack(env: Env) -> None:
    c = env.client()
    c.req("GET", "/stacks/netbox/card")
    c.req("GET", "/stacks/obsidian/card")
    before = env.ops.calls.count("stats")
    c.req("POST", "/stacks/netbox/action", form_for(c, op="restart"))
    c.req("GET", "/stacks/netbox/card")
    c.req("GET", "/stacks/obsidian/card")
    assert env.ops.calls.count("stats") == before + 1  # only netbox is looked at again


def test_there_is_no_home_screen_and_stacks_is_the_default(env: Env) -> None:
    c = env.client()
    _, page, _ = c.req("GET", "/stacks")
    assert ">Home</a>" not in page and "aria-current=page>Stacks" in page
    assert ">Catalog</a>" not in page  # this setup has no catalog screens
    assert "Sign out" in page
    assert c.req("GET", "/")[0] == 303  # "/" leads to the stacks
    assert Client(env.port).req("GET", "/")[0] == 303  # signed out: to the login
