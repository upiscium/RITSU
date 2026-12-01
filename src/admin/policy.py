"""Compose policy: reject configurations that amount to host-level access.

Runs on the resolved ``docker compose config --format json`` output. Violation
details contain service names, rule ids and paths only, never environment values.
v1 has no per-stack exceptions.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_HOST_KEYS = ("network_mode", "pid", "ipc", "uts", "userns_mode", "cgroup")
_UNSAFE_SECURITY_OPT = frozenset(
    {
        "seccomp:unconfined",
        "apparmor:unconfined",
        "label:disable",
        "no-new-privileges:false",
    }
)


@dataclass(frozen=True)
class Violation:
    service: str
    rule: str
    detail: str = ""


def _inside(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def validate_compose(config: dict[str, Any], stack_dir: Path) -> list[Violation]:
    root = os.path.realpath(stack_dir)
    out: list[Violation] = []
    services = config.get("services") or {}
    for name in sorted(services):
        svc = services[name] or {}

        def bad(rule: str, detail: str = "", _n: str = name) -> None:
            out.append(Violation(_n, rule, detail))

        if svc.get("privileged"):
            bad("privileged")
        if svc.get("cap_add"):
            bad("cap_add", ",".join(sorted(str(c) for c in svc["cap_add"])))
        if svc.get("devices"):
            bad("devices")
        for key in _HOST_KEYS:
            if svc.get(key) == "host":
                bad(f"{key}_host")
        for opt in svc.get("security_opt") or []:
            if str(opt).replace("=", ":") in _UNSAFE_SECURITY_OPT:
                bad("security_opt", str(opt))
        for vol in svc.get("volumes") or []:
            if not isinstance(vol, dict):
                bad("unrecognized_volume_form")  # fail closed
                continue
            if vol.get("type") != "bind":
                continue
            src = str(vol.get("source", ""))
            real = os.path.realpath(src)
            if os.path.basename(real) in ("docker.sock", "podman.sock") or src.endswith(
                ".sock"
            ):
                bad("docker_sock", src)
            elif not _inside(real, root):
                bad("bind_outside_stack", src)
        build = svc.get("build")
        if build:
            ctx = build if isinstance(build, str) else (build or {}).get("context")
            if ctx and "://" not in str(ctx):
                real_ctx = os.path.realpath(os.path.join(root, str(ctx)))
                if not _inside(real_ctx, root):
                    bad("build_context_outside_stack", str(ctx))
    return out
