"""Tests for the privileged helper and its client (#24 PR2). docker is a fake script."""

from __future__ import annotations

import ast
import json
import os
import stat
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from src.admin.editor import ComposeError, StackEditor
from src.admin.helper.executor import DockerCompose, HelperError
from src.admin.helper.server import HelperServer
from src.admin.helper_client import HelperClient
from src.admin.stacks import ManagedStacks

CONFIG = {"services": {"app": {"image": "x"}}}


class Fake:
    def __init__(self, tmp: Path) -> None:
        self.log = tmp / "docker.log"
        self.cfg = tmp / "config.json"
        self.cfg.write_text(json.dumps(CONFIG))
        self.mode = tmp / "mode"
        self.mode.write_text("ok")
        self.bin = tmp / "docker"
        self.bin.write_text(
            f"""#!/bin/sh
echo "$PWD|$*" >> {self.log}
[ "$(cat {self.mode})" = fail ] && echo "boom: something broke" >&2 && exit 3
case " $* " in
  *" config "*) cat {self.cfg} ;;
  *" ps "*) echo '{{"Service":"app","State":"running","ID":"aaaaaaaaaaaa1111"}}'; echo '{{"Service":"db","State":"running","ID":"bbbbbbbbbbbb2222"}}'; echo '{{"Service":"old","State":"exited","ID":"cccccccccccc3333"}}' ;;
  *" stats "*) echo '{{"ID":"aaaaaaaaaaaa","CPUPerc":"1.5%","MemUsage":"10MiB / 1GiB","MemPerc":"1.0%"}}'; echo '{{"ID":"bbbbbbbbbbbb","CPUPerc":"2.5%","MemUsage":"20MiB / 1GiB","MemPerc":"2.0%"}}' ;;
  *" images "*) echo '[{{"ContainerName":"c","ID":"sha256:abc"}}]' ;;
  *" logs "*) echo "line1"; echo "line2" ;;
  *) echo done ;;
esac
"""
        )
        self.bin.chmod(0o755)

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


@pytest.fixture
def env(tmp_path: Path) -> tuple[DockerCompose, Fake, Path]:
    root = tmp_path / "stacks"
    root.mkdir()
    d = root / "netbox"
    d.mkdir()
    (d / "compose.yml").write_text("{}")
    (d / ".env").write_text("A=1\n")
    (root / "other").mkdir()
    fake = Fake(tmp_path)
    return DockerCompose(ManagedStacks(root, ["netbox"]), str(fake.bin)), fake, d


def test_verbs_build_fixed_commands(env: Any) -> None:
    dc, fake, d = env
    assert dc.config("netbox") == CONFIG
    assert [r["Service"] for r in dc.ps("netbox")] == ["app", "db", "old"]
    assert dc.images("netbox")[0]["ID"] == "sha256:abc"
    assert dc.logs("netbox", "app", 50).splitlines() == ["line1", "line2"]
    dc.pull("netbox", ["app"])
    dc.build("netbox")
    dc.up("netbox", ["app"])
    calls = fake.calls()
    assert all(c.startswith(f"{d}|compose --project-directory {d}") for c in calls)
    assert any(
        "config --format json" in c and "--no-interpolate" not in c for c in calls
    )
    assert any("logs --no-color --tail 50 app" in c for c in calls)
    assert any(c.endswith("up -d app") for c in calls)
    assert not any(
        "--follow" in c or " -f " in c.replace(f"-f {d}/compose.yml", "") for c in calls
    )
    dc.config("netbox", interpolate=False)
    assert "--no-interpolate" in fake.calls()[-1]


def test_unmanaged_or_bad_stack_is_rejected_before_any_command(env: Any) -> None:
    dc, fake, _ = env
    for bad in ("other", "../etc", "missing", None, 5, ["netbox"]):
        with pytest.raises(HelperError):
            dc.ps(bad)
    assert fake.calls() == []


@pytest.mark.parametrize(
    "service",
    ["--privileged", "a;rm -rf /", "$(touch x)", "a b", "-f", "", "x" * 80, 5],
)
def test_service_names_cannot_inject_arguments(env: Any, service: Any) -> None:
    dc, fake, _ = env
    with pytest.raises(HelperError):
        dc.pull("netbox", [service])
    with pytest.raises(HelperError):
        dc.logs("netbox", service)
    assert fake.calls() == []


def test_argument_bounds(env: Any) -> None:
    dc, fake, _ = env
    for tail in (0, -1, 1001, "5", True, None):
        with pytest.raises(HelperError):
            dc.logs("netbox", tail=tail)
    with pytest.raises(HelperError):
        dc.pull("netbox", "app")  # not a list
    with pytest.raises(HelperError):
        dc.pull("netbox", ["a"] * 65)
    assert fake.calls() == []


def test_only_known_files_inside_the_stack_are_accepted(
    env: Any, tmp_path: Path
) -> None:
    dc, fake, d = env
    cand = d / ".ritsu" / "candidate"
    cand.mkdir(parents=True)
    (cand / "compose.yml").write_text("{}")
    (cand / ".env").write_text("A=1\n")
    assert dc.config("netbox", str(cand / "compose.yml"), str(cand / ".env")) == CONFIG
    (d / "evil.yml").write_text("{}")
    outside = tmp_path / "outside.yml"
    outside.write_text("{}")
    link = d / "compose.yaml"
    link.symlink_to(outside)
    before = len(fake.calls())
    for cf in ("/etc/passwd", str(d / "evil.yml"), str(outside), str(link), "../x", 5):
        with pytest.raises(HelperError):
            dc.config("netbox", cf)
    with pytest.raises(HelperError):
        dc.config("netbox", env_file="/etc/passwd")
    with pytest.raises(HelperError):
        dc.up("netbox", override_file=str(d / "evil.yml"))
    assert len(fake.calls()) == before


def test_override_file_is_appended_after_the_active_compose(env: Any) -> None:
    dc, fake, d = env
    ov = d / ".ritsu" / "override.yml"
    ov.parent.mkdir(exist_ok=True)
    ov.write_text(json.dumps({"services": {"app": {"image": "sha256:" + "a" * 64}}}))
    dc.up("netbox", override_file=str(ov))
    assert f"-f {d}/compose.yml -f {d}/.ritsu/override.yml" in fake.calls()[-1]


def test_failures_become_errors_without_leaking(env: Any) -> None:
    dc, fake, _ = env
    fake.mode.write_text("fail")
    with pytest.raises(HelperError, match="boom"):
        dc.pull("netbox")
    fake.mode.write_text("ok")
    fake.cfg.write_text("not json")
    with pytest.raises(HelperError, match="invalid JSON"):
        dc.config("netbox")
    missing = DockerCompose(dc._stacks, "/nonexistent/docker")
    with pytest.raises(HelperError, match="not available"):
        missing.ps("netbox")


def test_environment_is_minimal(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    dc, fake, _ = env
    monkeypatch.setenv("SOME_SECRET_TOKEN", "should-not-be-passed")
    fake.bin.write_text(
        f"#!/bin/sh\nenv > {fake.log.parent}/env.out\necho '{{\"services\":{{}}}}'\n"
    )
    dc.config("netbox")
    out = (fake.log.parent / "env.out").read_text()
    assert "SOME_SECRET_TOKEN" not in out


@pytest.fixture
def served(
    env: Any, tmp_path: Path
) -> Iterator[tuple[HelperClient, Fake, Path, HelperServer]]:
    dc, fake, d = env
    sock = tmp_path / "h.sock"
    srv = HelperServer(sock, dc, os.getuid())
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield HelperClient(sock, timeout=10), fake, d, srv
    finally:
        srv.shutdown()
        srv.server_close()


def test_client_server_roundtrip_and_socket_is_owner_only(served: Any) -> None:
    client, fake, _d, srv = served
    assert stat.S_IMODE(Path(srv.server_address).stat().st_mode) == 0o600
    assert [r["Service"] for r in client.ps("netbox")] == ["app", "db", "old"]
    assert client.logs("netbox", "app", 10).splitlines() == ["line1", "line2"]
    client.up("netbox", ["app"])
    assert any(c.endswith("up -d app") for c in fake.calls())
    with pytest.raises(ComposeError, match="invalid service"):
        client.pull("netbox", ["--privileged"])
    with pytest.raises(ComposeError, match="unknown stack"):
        client.ps("other")


def test_server_rejects_unknown_verbs_bad_json_and_other_peers(
    env: Any, tmp_path: Path
) -> None:
    import socket as sk

    dc, fake, _ = env
    sock = tmp_path / "h2.sock"
    srv = HelperServer(sock, dc, os.getuid())
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def raw(payload: bytes) -> dict[str, Any]:
        with sk.socket(sk.AF_UNIX) as s:
            s.connect(str(sock))
            s.sendall(payload)
            return json.loads(s.makefile("rb").readline())  # type: ignore[no-any-return]

    try:
        assert raw(b'{"verb":"exec","args":{}}\n')["error"] == "unknown verb"
        assert raw(b'{"verb":"ps","args":[]}\n')["ok"] is False
        assert (
            raw(b'{"verb":"ps","args":{"stack":"netbox","x":1}}\n')["error"]
            == "invalid arguments"
        )
        assert raw(b"not json\n")["error"] == "invalid JSON"
        assert raw(b"x" * 70000 + b"\n")["error"] == "request too large"
        assert fake.calls() == []
    finally:
        srv.shutdown()
        srv.server_close()
    other = tmp_path / "h3.sock"
    srv2 = HelperServer(
        other, dc, os.getuid() + 1
    )  # a different uid is the only allowed peer
    threading.Thread(target=srv2.serve_forever, daemon=True).start()
    try:
        with pytest.raises(ComposeError, match="peer not allowed"):
            HelperClient(other, timeout=5).ps("netbox")
    finally:
        srv2.shutdown()
        srv2.server_close()
    assert fake.calls() == []


def test_helper_unavailable_is_a_compose_error(tmp_path: Path) -> None:
    with pytest.raises(ComposeError, match="unavailable"):
        HelperClient(tmp_path / "missing.sock").ps("netbox")


def test_stack_editor_works_end_to_end_through_the_helper(served: Any) -> None:
    client, fake, d, _ = served
    editor = StackEditor(ManagedStacks(d.parent, ["netbox"]), client)
    ok = editor.propose("netbox", env_edits={"NAME": "x"})
    assert ok.ok
    fake.cfg.write_text(
        json.dumps({"services": {"app": {"image": "x", "privileged": True}}})
    )
    bad = editor.propose("netbox", env_edits={"NAME": "y"})
    assert not bad.ok and "policy: privileged" in bad.errors[0]
    assert (d / ".env").read_text() == "A=1\n"  # active files untouched


# AC-AD-05 (static part): web-side and gateway code can never run docker.
def test_web_side_and_gateway_modules_cannot_execute_commands() -> None:
    root = Path(__file__).resolve().parent.parent / "src"
    web_side = [
        *(root / "gateway").glob("*.py"),
        *(root / "admin").glob("*.py"),  # everything except the helper/ package
        *(root / "client_auth").glob("*.py"),
        *(root / "mcp_catalog").glob("*.py"),
    ]
    assert web_side
    banned = {"subprocess", "pty"}
    for path in web_side:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module.split(".")[0]]
            assert not banned & set(names), f"{path.name} imports {banned & set(names)}"
            is_os_exec = (
                isinstance(node, ast.Attribute)
                and node.attr in ("system", "popen", "execv", "spawn")
                and isinstance(node.value, ast.Name)
                and node.value.id == "os"
            )
            assert not is_os_exec, f"{path.name} runs a command via os"


def test_up_override_may_only_pin_images_by_id(env: Any) -> None:
    dc, fake, d = env
    ov = d / ".ritsu" / "override.yml"
    ov.parent.mkdir(exist_ok=True)
    good = {"services": {"app": {"image": "sha256:" + "b" * 64}}}
    ov.write_text(json.dumps(good))
    dc.up("netbox", override_file=str(ov))
    ran = len(fake.calls())
    bad_overrides: list[Any] = [
        {"services": {"app": {"image": "sha256:" + "b" * 64, "privileged": True}}},
        {"services": {"app": {"privileged": True}}},
        {"services": {"app": {"image": "evil/image:latest"}}},
        {"services": {"app": {"image": "sha256:short"}}},
        {"services": {"--x": {"image": "sha256:" + "b" * 64}}},
        {"services": {"app": {"image": "sha256:" + "b" * 64}}, "volumes": {}},
        {"services": []},
        ["not", "an", "object"],
    ]
    for bad in bad_overrides:
        ov.write_text(json.dumps(bad))
        with pytest.raises(HelperError):
            dc.up("netbox", override_file=str(ov))
    ov.write_text("not json")
    with pytest.raises(HelperError):
        dc.up("netbox", override_file=str(ov))
    assert len(fake.calls()) == ran  # none of the rejected requests reached docker


def test_up_refuses_a_config_that_violates_the_policy(env: Any) -> None:
    dc, fake, _ = env
    fake.cfg.write_text(
        json.dumps({"services": {"app": {"image": "x", "privileged": True}}})
    )
    with pytest.raises(HelperError, match="policy: privileged"):
        dc.up("netbox")
    assert not any(c.endswith("up -d") for c in fake.calls())  # `up` was never run
    fake.cfg.write_text(json.dumps(CONFIG))
    dc.up("netbox")
    assert fake.calls()[-1].endswith("up -d")


def test_lifecycle_verbs_build_fixed_commands_and_never_touch_volumes(env: Any) -> None:
    dc, fake, d = env
    dc.stop("netbox")
    dc.restart("netbox")
    dc.down("netbox")
    stop, restart, down = fake.calls()[-3:]
    assert stop.endswith(f"compose --project-directory {d} -f {d}/compose.yml stop")
    assert restart.endswith("restart") and down.endswith("compose.yml down")
    assert "-v" not in down.split() and "--volumes" not in down and "--rmi" not in down
    dc.restart("netbox", ["app"])
    assert fake.calls()[-1].endswith("restart app")
    with pytest.raises(HelperError):
        dc.stop("netbox", ["--all"])
    with pytest.raises(HelperError):
        dc.down("other")


def test_stats_asks_docker_only_about_running_containers_of_the_stack(env: Any) -> None:
    dc, fake, _ = env
    rows = dc.stats("netbox")
    call = fake.calls()[-1]
    assert "|stats --no-stream --format " in call
    assert "aaaaaaaaaaaa1111" in call and "bbbbbbbbbbbb2222" in call
    assert "cccccccccccc3333" not in call  # exited containers are not asked about
    assert {r["Service"] for r in rows} == {"app", "db"}
    assert {r["CPUPerc"] for r in rows} == {"1.5%", "2.5%"}
