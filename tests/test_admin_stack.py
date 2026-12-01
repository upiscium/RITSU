"""Offline tests for stack editing (#24 PR1): env handling, policy, versions, editor."""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
from pathlib import Path
from typing import Any

import pytest

from src.admin import envfile
from src.admin.editor import (
    ComposeError,
    InvalidProposal,
    StackBusy,
    StackEditor,
    StaleProposal,
)
from src.admin.policy import validate_compose
from src.admin.stacks import ManagedStacks, NotManaged
from src.admin.versions import VersionStore

SECRET = "dummy-" + secrets.token_hex(8)  # generated at runtime, not a real secret
BASE_COMPOSE = {"services": {"app": {"image": "x", "volumes": ["./data:/data"]}}}


class FakeRunner:
    """Stands in for ``docker compose config``. Compose files are JSON in tests
    (valid YAML); ``${VAR}`` is substituted from the env file."""

    def __init__(self) -> None:
        self.calls = 0
        self.leak_in_error = False

    def config(
        self,
        stack_dir: Path,
        compose_file: Path,
        env_file: Path | None,
        *,
        interpolate: bool,
    ) -> dict[str, Any]:
        self.calls += 1
        env = (
            envfile.values(envfile.parse_env(env_file.read_text())) if env_file else {}
        )
        text = compose_file.read_text()
        for key, val in env.items():
            text = text.replace("${" + key + "}", val)
        if re.search(r"\$\{[A-Za-z_]+\}", text):
            raise ComposeError("required variable is not set")
        try:
            data = json.loads(text)
        except ValueError:
            msg = "yaml: syntax error"
            if self.leak_in_error:
                msg += f" near {SECRET}"
            raise ComposeError(msg) from None
        for svc in data.get("services", {}).values():
            svc["volumes"] = [
                {
                    "type": "bind",
                    "source": str(stack_dir / v.split(":")[0][2:]),
                    "target": "/d",
                }
                if isinstance(v, str)
                else v
                for v in svc.get("volumes", [])
            ]
        return data  # type: ignore[no-any-return]


def make_stack(root: Path, name: str = "netbox") -> Path:
    d = root / name
    d.mkdir()
    (d / "compose.yml").write_text(json.dumps(BASE_COMPOSE))
    (d / ".env").write_text(f"# comment\nNAME=netbox\nAPI_TOKEN={SECRET}\n")
    return d


@pytest.fixture
def env(tmp_path: Path) -> tuple[StackEditor, FakeRunner, Path, list[dict[str, Any]]]:
    d = make_stack(tmp_path)
    (tmp_path / "other").mkdir()  # exists but is not managed
    events: list[dict[str, Any]] = []
    runner = FakeRunner()
    editor = StackEditor(ManagedStacks(tmp_path, ["netbox"]), runner, events.append)
    return editor, runner, d, events


# ---- .env -------------------------------------------------------------
def test_env_roundtrip_masking_and_edits() -> None:
    text = f"# c\nexport A=1\nAPI_TOKEN=\"{SECRET}\"\nDB_PASSWORD='p w'\nNOTE=hello # inline\n"
    lines = envfile.parse_env(text)
    assert envfile.values(lines) == {
        "A": "1",
        "API_TOKEN": SECRET,
        "DB_PASSWORD": "p w",
        "NOTE": "hello",
    }
    view = dict(envfile.masked_view(lines))
    assert view["API_TOKEN"] == envfile.MASK and view["DB_PASSWORD"] == envfile.MASK
    assert view["A"] == "1"
    assert SECRET not in repr(lines)
    out = envfile.apply_edits(
        lines, {"API_TOKEN": envfile.MASK, "A": "2", "NEW": "x y", "NOTE": None}
    )
    assert envfile.values(out)["API_TOKEN"] == SECRET  # masked placeholder = unchanged
    assert envfile.values(out)["A"] == "2" and envfile.values(out)["NEW"] == "x y"
    assert "NOTE" not in envfile.values(out)
    assert envfile.render(out).startswith("# c\n")  # comments kept
    cs = envfile.diff(lines, out)
    assert (cs.added, cs.removed, cs.changed) == (("NEW",), ("NOTE",), ("A",))
    with pytest.raises(envfile.EnvError):
        envfile.apply_edits(lines, {"UNKNOWN": envfile.MASK})


def test_env_errors_never_contain_values() -> None:
    for bad in (
        f"JUST_TEXT {SECRET}",
        f"A={SECRET}\nA=2",
        f'B="{SECRET}',
        f"1BAD={SECRET}",
    ):
        with pytest.raises(envfile.EnvError) as ei:
            envfile.parse_env(bad)
        assert SECRET not in str(ei.value)


# ---- policy -----------------------------------------------------------
def cfg(**svc: Any) -> dict[str, Any]:
    return {"services": {"app": {"image": "x", **svc}}}


def rules(config: dict[str, Any], d: Path) -> set[str]:
    return {v.rule for v in validate_compose(config, d)}


def test_policy_allows_normal_and_rejects_host_access(tmp_path: Path) -> None:
    d = tmp_path / "s"
    d.mkdir()
    inside = {"type": "bind", "source": str(d / "data"), "target": "/d"}
    assert rules(cfg(volumes=[inside], ports=["8080:80"]), d) == set()
    assert rules(cfg(privileged=True), d) == {"privileged"}
    assert rules(cfg(cap_add=["SYS_ADMIN"]), d) == {"cap_add"}
    assert rules(cfg(devices=["/dev/sda"]), d) == {"devices"}
    assert rules(cfg(network_mode="host", pid="host", ipc="host"), d) == {
        "network_mode_host",
        "pid_host",
        "ipc_host",
    }
    assert rules(cfg(security_opt=["seccomp=unconfined"]), d) == {"security_opt"}
    out = {"type": "bind", "source": "/etc", "target": "/e"}
    assert rules(cfg(volumes=[out]), d) == {"bind_outside_stack"}
    sock = {"type": "bind", "source": "/var/run/docker.sock", "target": "/s"}
    assert rules(cfg(volumes=[sock]), d) == {"docker_sock"}
    assert rules(cfg(volumes=["/etc:/e"]), d) == {"unrecognized_volume_form"}
    assert rules(cfg(build={"context": "/"}), d) == {"build_context_outside_stack"}
    assert rules(cfg(build="."), d) == set()
    named = {"type": "volume", "source": "data", "target": "/d"}
    assert rules(cfg(volumes=[named]), d) == set()


def test_policy_blocks_symlink_escape(tmp_path: Path) -> None:
    d = tmp_path / "s"
    d.mkdir()
    (d / "link").symlink_to("/etc")
    vol = {"type": "bind", "source": str(d / "link"), "target": "/e"}
    assert rules(cfg(volumes=[vol]), d) == {"bind_outside_stack"}


# ---- managed stacks (AC-AD-01) ---------------------------------------
def test_only_managed_stacks_are_visible(tmp_path: Path) -> None:
    make_stack(tmp_path)
    (tmp_path / "other").mkdir()
    (tmp_path / "escape").symlink_to("/etc")
    ms = ManagedStacks(tmp_path, ["netbox", "escape", "missing", "../x", "Bad Name"])
    assert ms.list() == ["netbox"]
    for name in ("other", "escape", "missing", "../x", "Bad Name"):
        with pytest.raises(NotManaged):
            ms.path(name)


# ---- editor -----------------------------------------------------------
def test_successful_edit_versions_and_audit_without_values(env: Any) -> None:
    editor, _, d, events = env
    view = editor.view("netbox")
    assert dict(view.env_masked)["API_TOKEN"] == envfile.MASK
    new_secret = "dummy-" + secrets.token_hex(8)
    p = editor.propose("netbox", env_edits={"API_TOKEN": new_secret, "NAME": "nb2"})
    assert p.ok and p.changes.changed == ("API_TOKEN", "NAME")
    assert new_secret not in repr(p) and SECRET not in repr(p)  # AC-AD-02
    vid = editor.apply(p, actor="admin")
    assert f"API_TOKEN={new_secret}" in (d / ".env").read_text()
    assert stat.S_IMODE((d / ".env").stat().st_mode) == 0o600
    assert editor.versions("netbox") == [vid]
    text = json.dumps(events)
    assert new_secret not in text and SECRET not in text
    assert (
        events[0]["changed_keys"] == ["API_TOKEN", "NAME"]
        and events[0]["actor"] == "admin"
    )
    assert not (d / ".ritsu" / "candidate" / ".env").exists()  # candidate cleaned up
    assert (
        stat.S_IMODE((d / ".ritsu" / "versions" / vid / ".env").stat().st_mode) == 0o600
    )


# AC-AD-03
def test_broken_or_violating_compose_never_touches_active_files(env: Any) -> None:
    editor, _, d, _ = env
    before = ((d / "compose.yml").read_bytes(), (d / ".env").read_bytes())
    p = editor.propose("netbox", compose_text="{ not yaml")
    assert not p.ok and p.errors[0].startswith("compose:")
    with pytest.raises(InvalidProposal):
        editor.apply(p, "admin")
    priv = json.dumps({"services": {"app": {"image": "x", "privileged": True}}})
    p2 = editor.propose("netbox", compose_text=priv)
    assert not p2.ok and "policy: privileged" in p2.errors[0]
    missing = json.dumps({"services": {"app": {"image": "${NOPE}"}}})
    assert not editor.propose("netbox", compose_text=missing).ok
    assert not editor.propose("netbox", env_edits={"bad key": "1"}).ok
    assert ((d / "compose.yml").read_bytes(), (d / ".env").read_bytes()) == before
    assert editor.versions("netbox") == []


def test_tool_errors_are_scrubbed_of_secret_values(env: Any) -> None:
    editor, runner, _, _ = env
    runner.leak_in_error = True
    p = editor.propose("netbox", compose_text="{ not yaml")
    assert SECRET not in " ".join(p.errors) and envfile.MASK in " ".join(p.errors)


def test_stale_proposal_is_rejected(env: Any) -> None:
    editor, _, d, _ = env
    p = editor.propose("netbox", env_edits={"NAME": "a"})
    (d / ".env").write_text("NAME=changed-elsewhere\n")
    with pytest.raises(StaleProposal):
        editor.apply(p, "admin")


def test_rollback_restores_and_is_revalidated(env: Any) -> None:
    editor, _, d, events = env
    original = (d / "compose.yml").read_text(), (d / ".env").read_text()
    v1 = editor.apply(editor.propose("netbox", env_edits={"NAME": "changed"}), "admin")
    assert "NAME=changed" in (d / ".env").read_text()
    editor.rollback("netbox", v1, "admin")
    assert ((d / "compose.yml").read_text(), (d / ".env").read_text()) == original
    assert len(editor.versions("netbox")) == 2  # rollback itself is versioned
    assert any(e["event"] == "stack_rollback" and e["result"] == "ok" for e in events)
    with pytest.raises(InvalidProposal):
        editor.rollback("netbox", "no-such-version", "admin")
    # a stored version that now violates policy is refused
    store = VersionStore(d)
    bad = store.save(
        json.dumps({"services": {"a": {"image": "x", "privileged": True}}}), ""
    )
    with pytest.raises(InvalidProposal):
        editor.rollback("netbox", bad, "admin")


def test_versions_are_pruned(tmp_path: Path) -> None:
    d = make_stack(tmp_path)
    store = VersionStore(d, keep=3)
    ids = [store.save("c", f"A={i}") for i in range(6)]
    assert store.list() == sorted(ids)[-3:]


def test_concurrent_edit_is_blocked_by_lock(env: Any) -> None:
    import fcntl

    editor, _, d, _ = env
    p = editor.propose("netbox", env_edits={"NAME": "a"})
    (d / ".ritsu").mkdir(exist_ok=True)
    fd = os.open(d / ".ritsu" / "lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(StackBusy):
            editor.apply(p, "admin")
    finally:
        os.close(fd)


def test_unmanaged_stack_cannot_be_edited(env: Any) -> None:
    editor, _, _, _ = env
    for fn in (editor.view, editor.versions):
        with pytest.raises(NotManaged):
            fn("other")
    with pytest.raises(NotManaged):
        editor.propose("other", env_edits={"A": "1"})
