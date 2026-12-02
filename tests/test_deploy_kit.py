"""The deployment kit (deploy/, docs/) stays consistent with the code and with itself."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import threading
import tomllib
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from src.admin.external import ExternalServers
from src.admin.web.config import load_config as load_web
from src.gateway.config import load_config as load_gateway
from src.mcp_catalog.fetch import McpFetcher
from src.mcp_catalog.labels import parse_candidate
from src.mcp_catalog.snapshot import classify_effect

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"
PLACEHOLDERS = {
    "<LAN cidr>": "192.168.0.0/16",
    "<tailnet cidr>": "100.64.0.0/10",
    "<tailnet-side address>": "127.0.0.2",
}


def filled(name: str, tmp: Path) -> Path:
    text = (DEPLOY / "config" / name).read_text()
    for k, v in PLACEHOLDERS.items():
        text = text.replace(k, v)
    text = re.sub(r"<[^>\n]+>", "placeholder", text)
    out = tmp / name.removesuffix(".example")
    out.write_text(text)
    return out


def unit(name: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for line in (DEPLOY / "systemd" / name).read_text().splitlines():
        if "=" in line and not line.startswith(("#", "[")):
            k, _, v = line.partition("=")
            out.setdefault(k.strip(), []).append(v.strip())
    return out


def words(values: list[str]) -> set[str]:
    # "-" marks an optional path (systemd ignores it when it does not exist): drop it for comparisons
    return {w.lstrip("-") for v in values for w in v.split()}


def inside(path: str, roots: set[str]) -> bool:
    p = Path(path)
    return any(p == Path(r) or Path(r) in p.parents for r in roots)


# ---- configuration examples load with the real loaders -------------------------
def test_config_examples_load_with_the_real_loaders(tmp_path: Path) -> None:
    gw = load_gateway(filled("gateway.toml.example", tmp_path))
    assert gw.status_group == "ritsu-read" and gw.status_file is not None
    assert [str(n) for n in gw.https_required_cidrs] == ["192.168.0.0/16"]  # LAN only
    assert [str(n) for n in gw.trusted_proxies] == ["127.0.0.1/32"]
    web = load_web(filled("admin-web.toml.example", tmp_path))
    hosts = {h for h, _ in web.binds}
    assert (
        "0.0.0.0" not in hosts and "127.0.0.1" in hosts
    )  # loopback is for the TLS proxy
    assert web.file_group == "ritsu-helper" and web.state_group == "ritsu-read"
    assert web.gateway_status_file == gw.status_file
    assert (
        web.auth_db == gw.auth_db and web.state_dir == gw.state_dir
    )  # one shared state
    helper = tomllib.loads(filled("helper.toml.example", tmp_path).read_text())[
        "helper"
    ]
    assert (
        helper["allowed_user"] == "ritsu-admin"
        and helper["socket_group"] == "ritsu-helper"
    )
    assert helper["socket"] == str(web.helper_socket)
    ext = ExternalServers(filled("external_servers.toml.example", tmp_path))
    labels = next(iter(ext.services().values()))["labels"]
    assert parse_candidate("@external", "x", labels) is not None


# ---- users, directories and units agree with each other ---------------------
def test_users_and_groups_separate_the_duties() -> None:
    lines = [
        ln.split()
        for ln in (DEPLOY / "sysusers.d" / "ritsu.conf").read_text().splitlines()
        if ln and not ln.startswith("#")
    ]
    members: dict[str, set[str]] = {}
    for kind, a, *rest in lines:
        if kind == "m":
            members.setdefault(rest[0], set()).add(a)
    assert members["docker"] == {
        "ritsu-helper"
    }  # docker (root-equivalent) only for the helper
    assert members["ritsu-read"] == {"ritsu-gw", "ritsu-admin"}
    assert (
        "ritsu-gw" not in members["ritsu-helper"]
    )  # the gateway cannot reach the helper
    assert members["ritsu-helper"] == {"ritsu-admin"}


def test_units_enforce_the_separation_and_are_hardened() -> None:
    gw, admin, helper = (
        unit(f"ritsu-{n}.service") for n in ("gateway", "admin-web", "admin-helper")
    )
    assert (gw["User"], admin["User"], helper["User"]) == (
        ["ritsu-gw"],
        ["ritsu-admin"],
        ["ritsu-helper"],
    )
    for u in (gw, admin, helper):
        assert u["NoNewPrivileges"] == ["yes"] and u["ProtectSystem"] == ["strict"]
        assert u["ProtectHome"] == ["yes"] and u["PrivateTmp"] == ["yes"]
        assert u["CapabilityBoundingSet"] == [""]  # no capabilities at all
    assert "docker" in words(helper["SupplementaryGroups"])
    for u in (gw, admin):
        assert "docker" not in words(u.get("SupplementaryGroups", []))
    assert {"/run/docker.sock", "/var/run/docker.sock", "/opt/stacks"} <= words(
        gw["InaccessiblePaths"]
    )
    assert "/opt/stacks" not in words(gw.get("ReadWritePaths", []))
    assert "/var/lib/ritsu/state" in words(gw["ReadOnlyPaths"])  # reads, never writes
    assert "/var/lib/ritsu/state" not in words(gw["ReadWritePaths"])
    assert {"/run/docker.sock", "/var/run/docker.sock"} <= words(
        admin["InaccessiblePaths"]
    )
    assert "ritsu-helper" in words(
        admin["SupplementaryGroups"]
    )  # may use the helper socket
    assert "ritsu-helper" not in words(gw.get("SupplementaryGroups", []))
    assert "/var/lib/ritsu" in words(
        helper["InaccessiblePaths"]
    )  # the helper never sees state
    assert "AF_UNIX" == helper["RestrictAddressFamilies"][0]
    for name in ("gateway", "admin-web", "admin-helper"):  # the entry points exist
        exe = unit(f"ritsu-{name}.service")["ExecStart"][0]
        module = re.search(r"-m (\S+)", exe)
        assert module and (ROOT / module.group(1).replace(".", "/")).exists()


def test_every_configured_path_is_covered_by_its_unit_and_by_tmpfiles(
    tmp_path: Path,
) -> None:
    gw_cfg = load_gateway(filled("gateway.toml.example", tmp_path))
    web_cfg = load_web(filled("admin-web.toml.example", tmp_path))
    gw, admin = unit("ritsu-gateway.service"), unit("ritsu-admin-web.service")
    gw_ro, gw_rw = words(gw["ReadOnlyPaths"]), words(gw["ReadWritePaths"])
    assert inside(str(gw_cfg.state_dir), gw_ro) and inside(str(gw_cfg.auth_db), gw_ro)
    assert inside(str(gw_cfg.access_log_dir), gw_rw) and inside(
        str(gw_cfg.status_file), gw_rw
    )
    admin_rw = words(admin["ReadWritePaths"])
    for path in (
        web_cfg.state_dir,
        web_cfg.auth_db,
        web_cfg.credentials_file,
        web_cfg.audit_dir,
        web_cfg.stacks_root,
    ):
        assert path is not None and inside(str(path), admin_rw), path
    assert inside(str(web_cfg.gateway_status_file), words(admin["ReadOnlyPaths"]))
    assert inside(str(web_cfg.external_servers_file), words(admin["ReadOnlyPaths"]))
    tmpfiles = {
        ln.split()[1]: ln.split()
        for ln in (DEPLOY / "tmpfiles.d" / "ritsu.conf").read_text().splitlines()
        if ln and not ln.startswith("#")
    }
    assert tmpfiles["/var/lib/ritsu/state"][2:5] == [
        "2750",
        "ritsu-admin",
        "ritsu-read",
    ]  # the gateway reads
    assert tmpfiles["/var/lib/ritsu/auth"][2:5] == ["2750", "ritsu-admin", "ritsu-read"]
    assert tmpfiles["/var/lib/ritsu/admin"][2:5] == [
        "0700",
        "ritsu-admin",
        "ritsu-admin",
    ]  # the gateway cannot
    assert (
        tmpfiles["/var/log/ritsu/gateway"][3] == "ritsu-gw"
        and tmpfiles["/var/log/ritsu/gateway"][2] == "0700"
    )
    assert tmpfiles["/run/ritsu-gateway"][4] == "ritsu-read"
    for needed in (
        str(gw_cfg.access_log_dir),
        str(web_cfg.audit_dir),
        str(web_cfg.state_dir),
    ):
        assert needed in tmpfiles, needed
    assert "RuntimeDirectory" in unit(
        "ritsu-admin-helper.service"
    )  # creates /run/ritsu


def test_firewall_and_proxy_examples_match_the_ports_in_the_configs() -> None:
    nft = (DEPLOY / "nftables" / "ritsu.nft.example").read_text()
    assert "policy drop" in nft
    # Found on the acceptance VM: `ip saddr { @lan, @tailnet }` is a syntax error in nft (a set
    # cannot be referenced inside an anonymous set), and the file must be re-loadable.
    assert "{ @" not in nft and ", @" not in nft
    assert "\ndelete table inet ritsu\n" in nft
    rules: dict[int, list[str]] = {}
    for line in nft.splitlines():
        m = re.search(r"tcp dport (\d+)\s+ip saddr (\S+) accept", line)
        if m:
            rules.setdefault(int(m.group(1)), []).append(m.group(2))
    assert set(rules) == {22, 443, 8080, 8443}  # nothing else is opened
    # the LAN's only way in to the gateway/admin web is the TLS proxy on 443
    assert rules[8080] == ["@tailnet"] and rules[8443] == ["@tailnet"]
    assert sorted(rules[443]) == ["@lan", "@tailnet"] and rules[22] == ["@lan"]
    proxy = (DEPLOY / "proxy" / "Caddyfile.example").read_text()
    assert (
        "reverse_proxy 127.0.0.1:8080" in proxy
        and "reverse_proxy 127.0.0.1:8443" in proxy
    )


# ---- the acceptance mock behaves as the procedure says ------------------------
@pytest.fixture
def mock(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[ModuleType, int]]:
    spec = importlib.util.spec_from_file_location(
        "mock_mcp_server", DEPLOY / "acceptance/mock-mcp/server.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    srv = module.make_server(0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield module, srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


def test_mock_mcp_is_fetchable_and_changes_with_its_environment(
    mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, port = mock
    url = f"http://127.0.0.1:{port}/mcp"
    v1 = McpFetcher(timeout=5).fetch(url)
    assert [t["name"] for t in v1.tools] == ["echo", "read_value", "write_value"]
    undeclared = next(t for t in v1.tools if t["name"] == "write_value")
    assert classify_effect(undeclared.get("annotations")).is_write  # treated as a write
    assert not classify_effect(v1.tools[0]["annotations"]).is_write
    monkeypatch.setenv("MOCK_TOOLS_VERSION", "2")
    v2 = McpFetcher(timeout=5).fetch(url)
    assert "extra_tool" in [t["name"] for t in v2.tools]
    assert (
        next(t for t in v2.tools if t["name"] == "echo")["description"]
        != v1.tools[0]["description"]
    )


def test_mock_mcp_health_and_calls(mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import http.client

    _, port = mock

    def get(path: str) -> int:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", path)
        status = c.getresponse().status
        c.close()
        return status

    assert get("/health") == 200 and get("/nope") == 404
    monkeypatch.setenv("MOCK_HEALTH", "fail")
    assert get("/health") == 500  # what the rollback test relies on

    def rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request(
            "POST",
            "/mcp",
            body=json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
            ),
        )
        out: dict[str, Any] = json.loads(c.getresponse().read())
        c.close()
        return out

    assert (
        rpc("tools/call", {"name": "echo", "arguments": {"text": "hi"}})["result"][
            "content"
        ][0]["text"]
        == "echo: hi"
    )
    assert rpc("nope", {})["error"]["code"] == -32601


def test_acceptance_stack_passes_its_own_rules() -> None:
    compose = (DEPLOY / "acceptance/mock-mcp/compose.yml").read_text()
    for banned in (
        "privileged",
        "cap_add",
        "network_mode",
        "/var/run/docker.sock",
        "devices:",
    ):
        assert banned not in compose
    assert (
        "build: ." in compose
        and '"127.0.0.1:18000:8000"' in compose
        and "healthcheck:" in compose
    )
    labels = dict(
        re.findall(
            r"^\s+(ritsu\.mcp\.[a-z]+): \"?([^\"\n]+)\"?$", compose, re.MULTILINE
        )
    )
    assert parse_candidate("acceptance-mock", "mock", labels) is not None
    dockerfile = (DEPLOY / "acceptance/mock-mcp/Dockerfile").read_text()
    # the stack files are 0640 (group-readable for the helper); COPY keeps that mode, so the
    # non-root user in the image could not read the script (found on the acceptance VM)
    assert "COPY --chmod=0644 server.py" in dockerfile
    assert "USER nobody" in dockerfile
    env = (DEPLOY / "acceptance/mock-mcp/.env.example").read_text()
    assert (
        "API_TOKEN=" in env and "MOCK_HEALTH=ok" in env
    )  # a secret-looking key to test masking
    assert os.access(DEPLOY / "acceptance/mock-mcp/server.py", os.R_OK)


def test_the_acceptance_procedure_covers_the_acceptance_criteria() -> None:
    doc = (ROOT / "docs" / "ACCEPTANCE.md").read_text()
    wanted = (
        [f"AC-AD-0{i}" for i in range(1, 7)]
        + [f"AC-GW-0{i}" for i in range(1, 7)]
        + [
            "AC-CL-01",
            "AC-CL-02",
            "AC-CL-03",
            "AC-CAT-01",
            "AC-CAT-02",
            "AC-CAT-04",
            "AC-HOST-01",
            "AC-HOST-02",
            "AC-HOST-04",
            "AC-MCP-01",
        ]
    )
    missing = [ac for ac in wanted if ac not in doc]
    assert not missing, missing
    deployment = (ROOT / "docs" / "DEPLOYMENT.md").read_text()
    assert "まだ確かめていないこと" in deployment and "PVE" in deployment


def test_state_directories_are_only_traversable_and_the_docs_record_the_run() -> None:
    tmpfiles = {
        ln.split()[1]: ln.split()
        for ln in (DEPLOY / "tmpfiles.d" / "ritsu.conf").read_text().splitlines()
        if ln and not ln.startswith("#")
    }
    # others may traverse /var/lib/ritsu (the gateway reaches its state through it) but not list it
    assert tmpfiles["/var/lib/ritsu"][2] == "0711"
    assert (
        tmpfiles["/opt/stacks"][2] == "0711"
    )  # the stacks' names are not listed to the gateway user
    deployment = (ROOT / "docs" / "DEPLOYMENT.md").read_text()
    for finding in (
        "RestrictSUIDSGID",
        "install -D",
        "docker-compose",
        "rollback_failed",
    ):
        assert finding in deployment, finding
    acceptance = (ROOT / "docs" / "ACCEPTANCE.md").read_text()
    assert "実施記録" in acceptance and "B6b" in acceptance


def test_boot_order_and_optional_paths_so_a_missing_path_cannot_stop_a_unit() -> None:
    """Found on the acceptance VM at boot: the gateway failed with status 226/NAMESPACE because
    /run/ritsu (created by the helper's unit) did not exist yet when it started."""
    for name in ("gateway", "admin-web", "admin-helper"):
        u = unit(f"ritsu-{name}.service")
        for entry in " ".join(u["InaccessiblePaths"]).split():
            assert entry.startswith("-"), f"{name}: {entry} must be optional (prefix -)"
    gw, admin, helper = (
        unit(f"ritsu-{n}.service") for n in ("gateway", "admin-web", "admin-helper")
    )
    assert "ritsu-admin-helper.service" in words(gw["After"])  # ordering only...
    assert (
        "Requires" not in gw and "BindsTo" not in gw
    )  # ...the gateway never depends on the helper
    assert "tailscaled.service" in words(admin["After"])  # it binds the tailnet address
    assert helper["RuntimeDirectoryPreserve"] == ["yes"]
    tmpfiles = {
        ln.split()[1]: ln.split()
        for ln in (DEPLOY / "tmpfiles.d" / "ritsu.conf").read_text().splitlines()
        if ln and not ln.startswith("#")
    }
    assert tmpfiles["/run/ritsu"][2:5] == ["0750", "ritsu-helper", "ritsu-helper"]
    assert (
        "restart: unless-stopped"
        in (DEPLOY / "acceptance/mock-mcp/compose.yml").read_text()
    )


def test_e2e_prepare_script_builds_stacks_with_mock_backends(tmp_path: Path) -> None:
    import subprocess

    root = Path(__file__).resolve().parent.parent / "deploy" / "acceptance" / "e2e"
    nb, ob = tmp_path / "nb", tmp_path / "ob"
    (nb / "tests").mkdir(parents=True)
    ob.mkdir()
    for d in (nb, ob):
        (d / "server.py").write_text("print('x')\n")
        (d / "requirements.txt").write_text("\n")
        (d / "compose.yml").write_text("services:\n  app:\n    build: .\n")
        (d / "Dockerfile").write_text("FROM scratch\nCOPY server.py .\n")
    (nb / "tests" / "mock_netbox.py").write_text("Handler = None\n")
    out = tmp_path / "out"
    subprocess.run(
        ["sh", str(root / "prepare.sh"), str(nb), str(ob), str(out)], check=True
    )
    for stack, mock in (("netbox", "mock-netbox"), ("obsidian", "mock-webdav")):
        text = (out / stack / "compose.yml").read_text()
        assert (
            mock in text and "ports:" not in text.split(mock)[1]
        )  # backend is not published
        assert (
            "COPY --chmod=0644 server.py ." in (out / stack / "Dockerfile").read_text()
        )
        assert "ALLOW_WRITE=false" in (out / stack / ".env").read_text()
