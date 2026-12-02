"""Group-shared files and socket mode for the admin web <-> helper split (#25 §0-1)."""

from __future__ import annotations

import grp
import os
import shutil
import stat
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from src.admin.editor import ComposeError, StackEditor
from src.admin.helper.executor import DockerCompose
from src.admin.helper.server import HelperServer
from src.admin.helper_client import HelperClient
from src.admin.perms import SharedAccess, file_perms
from src.admin.stacks import ManagedStacks
from src.admin.update import Updater
from src.admin.versions import VersionStore

GROUP = grp.getgrgid(os.getgid()).gr_name  # the only group a test user is sure to be in
GID = os.getgid()


def mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


class Runner:
    """Records what the helper (another user) would see while validating."""

    def __init__(self) -> None:
        self.seen: list[tuple[int, int, int, int]] = []

    def config(
        self,
        stack_dir: Path,
        compose_file: Path,
        env_file: Path | None,
        *,
        interpolate: bool,
    ) -> dict[str, Any]:
        assert env_file is not None
        self.seen.append(
            (
                mode(compose_file),
                compose_file.stat().st_gid,
                mode(env_file),
                mode(compose_file.parent),
            )
        )
        return {"services": {"app": {"image": "x"}}}


@pytest.fixture
def stack(tmp_path: Path) -> tuple[Path, ManagedStacks]:
    root = tmp_path / "stacks"
    d = root / "netbox"
    d.mkdir(parents=True)
    (d / "compose.yml").write_text("{}")
    (d / ".env").write_text("NAME=x\n")
    return d, ManagedStacks(root, ["netbox"])


def test_default_stays_owner_only(stack: Any) -> None:
    d, stacks = stack
    runner = Runner()
    editor = StackEditor(stacks, runner)  # type: ignore[arg-type]
    editor.apply(editor.propose("netbox", env_edits={"NAME": "y"}), "admin")
    assert mode(d / ".env") == 0o600 and mode(d / ".ritsu") == 0o700
    assert runner.seen[0][2] == 0o600 and runner.seen[0][3] == 0o700


def test_shared_access_makes_exactly_the_helper_files_group_readable(
    stack: Any,
) -> None:
    d, stacks = stack
    runner = Runner()
    shared = SharedAccess(group=GROUP)
    editor = StackEditor(stacks, runner, shared=shared)  # type: ignore[arg-type]
    editor.apply(editor.propose("netbox", env_edits={"NAME": "y"}), "admin")
    # what the helper sees while validating: readable candidate files in a traversable dir
    c_mode, c_gid, e_mode, dir_mode = runner.seen[0]
    assert (c_mode, e_mode, c_gid, dir_mode) == (0o640, 0o640, GID, 0o750)
    # the active files the helper runs `docker compose` against
    for f in (d / "compose.yml", d / ".env"):
        assert mode(f) == 0o640 and f.stat().st_gid == GID
    # ...and the metadata directory kept its shared mode (the version store must not reset it)
    assert mode(d / ".ritsu") == 0o750 and (d / ".ritsu").stat().st_gid == GID
    # but nothing else is shared: versions (they hold old secrets) and the lock stay owner-only
    versions = d / ".ritsu" / "versions"
    assert mode(versions) == 0o700
    for v in versions.iterdir():
        assert mode(v) == 0o700 and mode(v / ".env") == 0o600
    assert mode(d / ".ritsu" / "lock") == 0o600


def test_rollback_keeps_the_shared_modes(stack: Any) -> None:
    d, stacks = stack
    editor = StackEditor(stacks, Runner(), shared=SharedAccess(group=GROUP))  # type: ignore[arg-type]
    v1 = editor.apply(editor.propose("netbox", env_edits={"NAME": "changed"}), "admin")
    editor.rollback("netbox", v1, "admin")
    assert mode(d / ".env") == 0o640 and mode(d / ".ritsu") == 0o750


class Ops:
    def __init__(self, d: Path) -> None:
        self.d = d
        self.override_seen: tuple[int, int, int] | None = None
        self.phase = "before"

    def ps(self, stack: str) -> list[dict[str, Any]]:
        health = "healthy" if self.phase != "updated" else "unhealthy"
        return [
            {
                "Service": "app",
                "Name": f"{stack}-app-1",
                "State": "running",
                "Health": health,
            }
        ]

    def images(self, stack: str) -> list[dict[str, Any]]:
        return [{"ContainerName": f"{stack}-app-1", "ID": "sha256:" + "a" * 64}]

    def pull(self, stack: str, services: list[str] | None = None) -> str:
        return ""

    def build(self, stack: str, services: list[str] | None = None) -> str:
        return ""

    def up(
        self,
        stack: str,
        services: list[str] | None = None,
        override_file: str | None = None,
    ) -> str:
        if override_file is None:
            self.phase = "updated"
        else:
            p = Path(override_file)
            self.override_seen = (mode(p), p.stat().st_gid, mode(p.parent))
            self.phase = "rolledback"
        return ""


def test_rollback_override_is_readable_by_the_helper_group(stack: Any) -> None:
    d, stacks = stack
    ops = Ops(d)
    updater = Updater(
        stacks,
        ops,
        lambda s: {},
        shared=SharedAccess(group=GROUP),  # type: ignore[arg-type]
        health_timeout=0,
        sleep=lambda s: None,
    )
    assert updater.update("netbox", "admin").status == "rolled_back"
    assert ops.override_seen == (0o640, GID, 0o750)
    assert not (d / ".ritsu" / "override.yml").exists()


def test_version_store_does_not_reset_an_existing_shared_meta_dir(
    tmp_path: Path,
) -> None:
    meta = tmp_path / ".ritsu"
    meta.mkdir()
    os.chmod(meta, 0o2750)
    VersionStore(tmp_path).save("c", "e")
    assert mode(meta) == 0o2750 and mode(meta / "versions") == 0o700


def test_shared_access_helpers() -> None:
    assert file_perms(None, 0o600) == (0o600, None)
    assert file_perms(SharedAccess(), 0o600) == (0o600, None)  # no group = unchanged
    assert file_perms(SharedAccess(group=GROUP), 0o600) == (0o640, GID)
    with pytest.raises(KeyError):
        SharedAccess(group="no-such-group-xyz").gid()  # a config mistake fails loudly


@pytest.fixture
def helper_env(tmp_path: Path) -> Iterator[tuple[DockerCompose, Path]]:
    root = tmp_path / "stacks"
    (root / "netbox").mkdir(parents=True)
    (root / "netbox" / "compose.yml").write_text("{}")
    fake = tmp_path / "docker"
    fake.write_text('#!/bin/sh\necho \'[{"Service":"app"}]\'\n')
    fake.chmod(0o755)
    yield DockerCompose(ManagedStacks(root, ["netbox"]), str(fake)), tmp_path


def serve(dc: DockerCompose, sock: Path, **kw: Any) -> HelperServer:
    srv = HelperServer(sock, dc, **kw)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_socket_mode_and_group_are_configurable_but_the_peer_uid_still_decides(
    helper_env: Any,
) -> None:
    dc, tmp = helper_env
    default = serve(dc, tmp / "a.sock", allowed_uid=os.getuid())
    shared = serve(
        dc, tmp / "b.sock", allowed_uid=os.getuid(), socket_mode=0o660, socket_gid=GID
    )
    other = serve(
        dc,
        tmp / "c.sock",
        allowed_uid=os.getuid() + 1,
        socket_mode=0o660,
        socket_gid=GID,
    )
    try:
        assert mode(tmp / "a.sock") == 0o600  # default is unchanged
        assert mode(tmp / "b.sock") == 0o660 and (tmp / "b.sock").stat().st_gid == GID
        assert HelperClient(tmp / "b.sock", timeout=5).ps("netbox") == [
            {"Service": "app"}
        ]
        # a more permissive socket does not let another user in: the uid check remains
        with pytest.raises(ComposeError, match="peer not allowed"):
            HelperClient(tmp / "c.sock", timeout=5).ps("netbox")
    finally:
        for s in (default, shared, other):
            s.shutdown()
            s.server_close()


def test_helper_config_accepts_mode_and_group(
    helper_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.admin.helper import __main__ as helper_main

    _dc, tmp = helper_env
    cfg = tmp / "helper.toml"
    cfg.write_text(
        f"""[helper]
stacks_root = "{tmp / "stacks"}"
managed_stacks = ["netbox"]
socket = "{tmp / "h.sock"}"
allowed_uid = {os.getuid()}
socket_mode = "0660"
socket_group = "{GROUP}"
"""
    )
    started: dict[str, Any] = {}

    def fake_serve(self: HelperServer, poll_interval: float = 0.5) -> None:
        started["mode"] = mode(tmp / "h.sock")
        started["gid"] = (tmp / "h.sock").stat().st_gid
        raise KeyboardInterrupt

    monkeypatch.setattr(HelperServer, "serve_forever", fake_serve)
    assert helper_main.main(["--config", str(cfg)]) == 0
    assert started == {"mode": 0o660, "gid": GID}


def test_a_refused_peer_always_learns_why(helper_env: Any) -> None:
    """The server reads the request before refusing, so a refused client is never cut off
    mid-send (which used to surface intermittently as "helper unavailable")."""
    dc, _tmp = helper_env
    # AF_UNIX paths are limited to ~107 characters and CI temp directories are long,
    # so the socket lives in its own short directory.
    short = Path(tempfile.mkdtemp(prefix="rs", dir="/tmp"))
    sock = short / "r.sock"
    srv = serve(dc, sock, allowed_uid=os.getuid() + 1)
    try:
        for _ in range(60):
            with pytest.raises(ComposeError, match="peer not allowed"):
                HelperClient(sock, timeout=5).ps("netbox")
    finally:
        srv.shutdown()
        srv.server_close()
        shutil.rmtree(short, ignore_errors=True)


def test_the_directory_helper_never_asks_for_setuid_or_setgid_bits(
    stack: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The admin web unit sets RestrictSUIDSGID=yes: a chmod with a setgid/setuid bit is refused
    with EPERM there (found on the acceptance VM). Nothing in the editor/updater may ask for one."""
    d, stacks = stack
    real = os.chmod

    def strict_chmod(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        if mode & 0o7000:
            raise PermissionError(1, "Operation not permitted", str(path))
        real(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", strict_chmod)
    shared = SharedAccess(group=GROUP)
    editor = StackEditor(stacks, Runner(), shared=shared)  # type: ignore[arg-type]
    v1 = editor.apply(editor.propose("netbox", env_edits={"NAME": "a"}), "admin")
    editor.rollback("netbox", v1, "admin")
    ops = Ops(d)
    Updater(  # type: ignore[arg-type]
        stacks, ops, lambda s: {}, shared=shared, health_timeout=0, sleep=lambda s: None
    ).update("netbox", "admin")


def test_prepare_dir_is_idempotent_and_repairs_a_wrong_mode(tmp_path: Path) -> None:
    from src.admin.perms import prepare_dir

    shared = SharedAccess(group=GROUP)
    d = tmp_path / "meta"
    prepare_dir(d, shared)
    assert mode(d) == 0o750 and d.stat().st_gid == GID
    before = d.stat().st_ctime_ns
    prepare_dir(d, shared)
    assert d.stat().st_ctime_ns == before  # nothing was touched the second time
    os.chmod(d, 0o700)  # e.g. created earlier by a run without sharing
    prepare_dir(d, shared)
    assert mode(d) == 0o750
    prepare_dir(tmp_path / "private", None)
    assert mode(tmp_path / "private") == 0o700
