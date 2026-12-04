"""Runs ``docker compose`` with a fixed set of verbs. No shell, no free-form
arguments: every value is validated before it reaches the command line."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from src.admin.editor import COMPOSE_NAMES, ComposeError
from src.admin.policy import validate_compose
from src.admin.stacks import ManagedStacks, NotManaged

_SERVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
_ENV_PASSTHROUGH = ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG", "XDG_RUNTIME_DIR")
MAX_OUTPUT = 8 * 1024 * 1024
MAX_TAIL = 1000
VERBS = (
    "config",
    "ps",
    "logs",
    "pull",
    "build",
    "up",
    "images",
    "stop",
    "restart",
    "down",
    "stats",
)


class HelperError(ComposeError):
    """Rejected request or failed command. Messages never contain file contents."""


def _services(services: Any) -> list[str]:
    if services is None:
        return []
    if not isinstance(services, list) or len(services) > 64:
        raise HelperError("services must be a short list of names")
    for s in services:
        if not isinstance(s, str) or not _SERVICE_RE.fullmatch(s):
            raise HelperError("invalid service name")
    return list(services)


class DockerCompose:
    def __init__(
        self,
        stacks: ManagedStacks,
        docker_bin: str = "docker",
        timeouts: dict[str, int] | None = None,
    ) -> None:
        self._stacks = stacks
        self._docker = docker_bin
        t = {"config": 60, "ps": 60, "logs": 60, "images": 60}
        t |= {"pull": 900, "build": 1800, "up": 900}
        t |= {"stop": 180, "restart": 300, "down": 300, "stats": 60}
        self._timeouts = t | (timeouts or {})

    # -- validation -----------------------------------------------------
    def _stack_dir(self, stack: Any) -> Path:
        if not isinstance(stack, str):
            raise HelperError("invalid stack")
        try:
            return self._stacks.path(stack)
        except NotManaged:
            raise HelperError("unknown stack") from None

    @staticmethod
    def _file(stack_dir: Path, value: Any, *, allow: tuple[str, ...], name: str) -> str:
        """Only well-known files inside the stack directory (never symlinks)."""
        if not isinstance(value, str):
            raise HelperError(f"invalid {name}")
        if os.path.islink(value):
            raise HelperError(f"{name} must not be a symlink")
        real, root = os.path.realpath(value), os.path.realpath(stack_dir)
        rel = os.path.relpath(real, root)
        if rel.startswith("..") or rel not in allow:
            raise HelperError(f"{name} is not an allowed file")
        return real

    def _active_compose(self, stack_dir: Path) -> str:
        for n in COMPOSE_NAMES:
            if (stack_dir / n).exists():
                return str(stack_dir / n)
        raise HelperError("stack has no compose file")

    def _base(
        self, stack_dir: Path, files: list[str], env_file: str | None
    ) -> list[str]:
        cmd = [self._docker, "compose", "--project-directory", str(stack_dir)]
        for f in files:
            cmd += ["-f", f]
        if env_file:
            cmd += ["--env-file", env_file]
        return cmd

    def _run(self, verb: str, stack_dir: Path, cmd: list[str]) -> str:
        env = {k: os.environ[k] for k in _ENV_PASSTHROUGH if k in os.environ}
        try:
            proc = subprocess.run(
                cmd,
                cwd=stack_dir,
                env=env,
                capture_output=True,
                timeout=self._timeouts[verb],
                check=False,
            )
        except FileNotFoundError:
            raise HelperError("docker is not available") from None
        except subprocess.TimeoutExpired:
            raise HelperError(f"{verb} timed out") from None
        if proc.returncode != 0:
            msg = proc.stderr.decode(errors="replace").strip()[:500]
            raise HelperError(f"{verb} failed: {msg}")
        return proc.stdout[:MAX_OUTPUT].decode(errors="replace")

    # -- verbs ----------------------------------------------------------
    def config(
        self,
        stack: Any,
        compose_file: Any = None,
        env_file: Any = None,
        interpolate: bool = True,
    ) -> dict[str, Any]:
        d = self._stack_dir(stack)
        cand = tuple(f".ritsu/candidate/{n}" for n in COMPOSE_NAMES)
        cf = (
            self._file(d, compose_file, allow=COMPOSE_NAMES + cand, name="compose_file")
            if compose_file is not None
            else self._active_compose(d)
        )
        ef = (
            self._file(
                d, env_file, allow=(".env", ".ritsu/candidate/.env"), name="env_file"
            )
            if env_file is not None
            else None
        )
        cmd = self._base(d, [cf], ef) + ["config", "--format", "json"]
        if not interpolate:
            cmd.append("--no-interpolate")
        out = self._run("config", d, cmd)
        try:
            data = json.loads(out)
        except ValueError:
            raise HelperError("config returned invalid JSON") from None
        if not isinstance(data, dict):
            raise HelperError("config returned unexpected output")
        return data

    def ps(self, stack: Any) -> list[dict[str, Any]]:
        d = self._stack_dir(stack)
        out = self._run(
            "ps",
            d,
            self._base(d, [self._active_compose(d)], None)
            + ["ps", "--all", "--format", "json"],
        )
        return _json_records(out)

    def images(self, stack: Any) -> list[dict[str, Any]]:
        d = self._stack_dir(stack)
        out = self._run(
            "images",
            d,
            self._base(d, [self._active_compose(d)], None)
            + ["images", "--format", "json"],
        )
        return _json_records(out)

    def logs(self, stack: Any, service: Any = None, tail: Any = 200) -> str:
        d = self._stack_dir(stack)
        if (
            isinstance(tail, bool)
            or not isinstance(tail, int)
            or not 1 <= tail <= MAX_TAIL
        ):
            raise HelperError(f"tail must be 1..{MAX_TAIL}")
        svcs = _services([service] if service is not None else None)
        cmd = self._base(d, [self._active_compose(d)], None)
        cmd += ["logs", "--no-color", "--tail", str(tail)] + svcs  # never --follow
        return self._run("logs", d, cmd)

    def pull(self, stack: Any, services: Any = None) -> str:
        d = self._stack_dir(stack)
        cmd = (
            self._base(d, [self._active_compose(d)], None)
            + ["pull"]
            + _services(services)
        )
        return self._run("pull", d, cmd)

    def build(self, stack: Any, services: Any = None) -> str:
        d = self._stack_dir(stack)
        cmd = (
            self._base(d, [self._active_compose(d)], None)
            + ["build"]
            + _services(services)
        )
        return self._run("build", d, cmd)

    def up(self, stack: Any, services: Any = None, override_file: Any = None) -> str:
        d = self._stack_dir(stack)
        files = [self._active_compose(d)]
        if override_file is not None:
            allow = ("override.yml",)
            files.append(
                self._file(
                    d,
                    override_file,
                    allow=tuple(f".ritsu/{a}" for a in allow),
                    name="override_file",
                )
            )
        svcs = _services(services)
        if override_file is not None:
            _check_override(files[1])
        # Defense in depth: the resolved config must pass the compose policy at apply time,
        # even if the files were changed outside the editor.
        cfg_out = self._run(
            "config", d, self._base(d, files, None) + ["config", "--format", "json"]
        )
        try:
            resolved = json.loads(cfg_out)
        except ValueError:
            raise HelperError("config returned invalid JSON") from None
        violations = validate_compose(resolved, d)
        if violations:
            v = violations[0]
            raise HelperError(f"policy: {v.rule} in service {v.service}")
        cmd = self._base(d, files, None) + ["up", "-d"] + svcs
        return self._run("up", d, cmd)

    def stop(self, stack: Any, services: Any = None) -> str:
        d = self._stack_dir(stack)
        cmd = (
            self._base(d, [self._active_compose(d)], None)
            + ["stop"]
            + _services(services)
        )
        return self._run("stop", d, cmd)

    def restart(self, stack: Any, services: Any = None) -> str:
        d = self._stack_dir(stack)
        cmd = (
            self._base(d, [self._active_compose(d)], None)
            + ["restart"]
            + _services(services)
        )
        return self._run("restart", d, cmd)

    def down(self, stack: Any) -> str:
        """Remove the stack's containers and networks. Never volumes, images or orphans."""
        d = self._stack_dir(stack)
        cmd = self._base(d, [self._active_compose(d)], None) + ["down"]
        return self._run("down", d, cmd)

    def stats(self, stack: Any) -> list[dict[str, Any]]:
        """One-shot CPU / memory of the stack's running containers (never streams)."""
        d = self._stack_dir(stack)
        running: dict[str, str] = {}
        for row in self.ps(stack):
            cid, state = row.get("ID"), row.get("State")
            if (
                state == "running"
                and isinstance(cid, str)
                and _CONTAINER_ID_RE.fullmatch(cid)
            ):
                running[cid] = str(row.get("Service", ""))
        if not running:
            return []
        cmd = [self._docker, "stats", "--no-stream", "--format", "{{json .}}"]
        out = self._run("stats", d, cmd + list(running))
        result: list[dict[str, Any]] = []
        for rec in _json_records(out):
            short = str(rec.get("ID", ""))
            service = next((s for c, s in running.items() if c.startswith(short)), "")
            result.append(
                {
                    "Service": service,
                    "CPUPerc": str(rec.get("CPUPerc", "")),
                    "MemUsage": str(rec.get("MemUsage", "")),
                    "MemPerc": str(rec.get("MemPerc", "")),
                }
            )
        return result


_CONTAINER_ID_RE = re.compile(r"^[0-9a-f]{12,64}$")
_IMAGE_ID_RE = re.compile(r"^(sha256:)?[0-9a-f]{12,64}$")


def _check_override(path: str) -> None:
    """The override may only pin service images by ID (used for rollback)."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        raise HelperError("override file is not valid JSON") from None
    services = data.get("services") if isinstance(data, dict) else None
    if (
        not isinstance(data, dict)
        or set(data) != {"services"}
        or not isinstance(services, dict)
    ):
        raise HelperError("override may only contain services")
    for name, body in services.items():
        if (
            not isinstance(name, str)
            or not _SERVICE_RE.fullmatch(name)
            or not isinstance(body, dict)
            or set(body) != {"image"}
            or not isinstance(body["image"], str)
            or not _IMAGE_ID_RE.fullmatch(body["image"])
        ):
            raise HelperError("override may only pin images by ID")


def _json_records(out: str) -> list[dict[str, Any]]:
    """``--format json`` is a JSON array on some compose versions and NDJSON on others."""
    out = out.strip()
    if not out:
        return []
    try:
        data = json.loads(out)
        items = data if isinstance(data, list) else [data]
    except ValueError:
        try:
            items = [json.loads(line) for line in out.splitlines() if line.strip()]
        except ValueError:
            raise HelperError("unparseable output") from None
    if not all(isinstance(i, dict) for i in items):
        raise HelperError("unexpected output")
    return items
