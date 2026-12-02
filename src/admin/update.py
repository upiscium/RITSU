"""One-operation stack update with health check and automatic rollback (#24 PR4).

pull -> build -> up -d -> container health -> catalog refresh. If anything after
``pull``/``build`` fails, the services are recreated from the previously recorded
image IDs (a generated override that may only pin images by ID). The outcome is
audited with codes and service names only; tool output is scrubbed before it is
returned.
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from src.mcp_catalog.registry import RegistrationError, Registry
from src.mcp_catalog.snapshot import CatalogDiff

from . import envfile
from .editor import ComposeError, _atomic_write
from .locks import stack_lock
from .perms import SharedAccess, file_perms, prepare_dir
from .stacks import ManagedStacks

AUDIT_FIELDS = frozenset({"event", "stack", "services", "actor", "result", "reason"})
_IMAGE_ID_RE = re.compile(r"^(sha256:)?[0-9a-f]{12,64}$")
# A container in one of these states will not become healthy by waiting.
_BAD_STATES = ("exited", "dead", "restarting", "removing")

OK = "ok"
FAILED = "failed"  # nothing was changed
ROLLED_BACK = "rolled_back"
ROLLBACK_FAILED = "rollback_failed"
FAILED_NO_ROLLBACK = "failed_no_rollback"


class StackOps(Protocol):
    def ps(self, stack: str) -> list[dict[str, Any]]: ...
    def images(self, stack: str) -> list[dict[str, Any]]: ...
    def pull(self, stack: str, services: list[str] | None = None) -> str: ...
    def build(self, stack: str, services: list[str] | None = None) -> str: ...
    def up(
        self,
        stack: str,
        services: list[str] | None = None,
        override_file: str | None = None,
    ) -> str: ...


Refresher = Callable[[str], dict[str, "CatalogDiff | RegistrationError | None"]]


@dataclass(frozen=True)
class UpdateResult:
    status: str
    stack: str
    reason: str = ""
    message: str = ""  # scrubbed tool output, for the administrator
    steps: tuple[str, ...] = ()
    pinned: tuple[str, ...] = ()  # services recreated from their previous image
    catalog: dict[str, Any] = field(default_factory=dict)


def make_stack_refresher(registry: Registry) -> Refresher:
    """Refresh every registered MCP server that lives in the given stack."""

    def refresh(stack: str) -> dict[str, CatalogDiff | RegistrationError | None]:
        out: dict[str, CatalogDiff | RegistrationError | None] = {}
        for name, reg in sorted(registry.registrations().items()):
            if reg["stack"] != stack:
                continue
            try:
                out[name] = registry.refresh(name)
            except RegistrationError as exc:
                out[name] = exc
        return out

    return refresh


def _summary(
    server: str,
    value: CatalogDiff | RegistrationError | None,
    pending: Callable[[str], list[str]] | None,
) -> dict[str, Any]:
    if isinstance(value, RegistrationError):
        return {"status": "error", "reason": value.reason}
    out: dict[str, Any]
    if value is None:
        out = {"status": "first_snapshot"}
    else:
        out = {
            "status": "unchanged" if value.empty else "changed",
            "added": list(value.added),
            "removed": list(value.removed),
            "changed": [name for name, _ in value.changed],
        }
    if pending is not None:
        out["unpublished_tools"] = pending(
            server
        )  # need approval before they are exposed
    return out


class Updater:
    def __init__(
        self,
        stacks: ManagedStacks,
        ops: StackOps,
        refresh_catalog: Refresher,
        audit: Callable[[dict[str, Any]], None] | None = None,
        pending_tools: Callable[[str], list[str]] | None = None,
        health_timeout: float = 120.0,
        health_interval: float = 2.0,
        stable_polls: int = 3,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        shared: SharedAccess | None = None,
    ) -> None:
        self._shared = shared
        self._stacks = stacks
        self._ops = ops
        self._refresh = refresh_catalog
        self._audit = audit or (lambda event: None)
        self._pending = pending_tools
        self._timeout = health_timeout
        self._interval = health_interval
        self._stable_polls = max(1, stable_polls)
        self._clock = clock
        self._sleep = sleep

    # -- helpers --------------------------------------------------------
    def _log(self, **fields: Any) -> None:
        extra = set(fields) - AUDIT_FIELDS
        if extra:
            raise ValueError(f"fields not allowed in audit: {sorted(extra)}")
        self._audit(fields)

    def _record_images(self, stack: str, services: list[str] | None) -> dict[str, str]:
        by_container = {
            i.get("ContainerName"): i.get("ID") for i in self._ops.images(stack)
        }
        out: dict[str, str] = {}
        for row in self._ops.ps(stack):
            svc = row.get("Service")
            image = by_container.get(row.get("Name"))
            wanted = services is None or svc in services
            ok_ids = isinstance(svc, str) and isinstance(image, str)
            if wanted and ok_ids and _IMAGE_ID_RE.fullmatch(str(image)):
                out[str(svc)] = str(image)
        return out

    def _healthy(self, stack: str, services: list[str] | None) -> tuple[bool, str]:
        """Healthy only after several CONSECUTIVE good observations.

        ``Health`` is empty both for a container without a healthcheck and for one that
        has just started, so a single good-looking poll proves nothing: on the acceptance
        VM a container that crashed milliseconds after start was reported healthy by
        the first poll. A crash inside the observation window is caught instead.
        """
        deadline = self._clock() + self._timeout
        streak = 0
        while True:
            rows = [
                r
                for r in self._ops.ps(stack)
                if services is None or r.get("Service") in services
            ]
            if not rows:
                return False, "no_containers"
            if any(
                r.get("State") in _BAD_STATES or r.get("Health") == "unhealthy"
                for r in rows
            ):
                return False, "unhealthy"
            if all(
                r.get("State") == "running" and r.get("Health") in (None, "", "healthy")
                for r in rows
            ):
                streak += 1
                if streak >= self._stable_polls:
                    return True, ""
            else:
                streak = 0  # e.g. still "starting"
                if self._clock() >= deadline:
                    return False, "health_timeout"
            self._sleep(self._interval)

    def _rollback(
        self,
        d: Path,
        stack: str,
        services: list[str] | None,
        before: dict[str, str],
        reason: str,
        steps: list[str],
        secrets: set[str],
        actor: str,
        message: str,
    ) -> UpdateResult:
        names = sorted(before)
        svc_arg = list(services) if services else None
        if not names:
            self._log(
                event="update_failed",
                stack=stack,
                actor=actor,
                result=FAILED_NO_ROLLBACK,
                reason=reason,
            )
            return UpdateResult(
                FAILED_NO_ROLLBACK, stack, reason, message, tuple(steps)
            )
        override = d / ".ritsu" / "override.yml"
        mode, gid = file_perms(self._shared, 0o600)  # the helper must read it
        _atomic_write(
            override,
            json.dumps({"services": {s: {"image": before[s]} for s in names}}),
            mode,
            gid,
        )
        try:
            steps.append("rollback_up")
            self._ops.up(stack, svc_arg, str(override))
            ok, why = self._healthy(stack, svc_arg)
        except ComposeError as exc:
            ok, why = False, "rollback_up_failed"
            message += " | " + envfile.scrub(str(exc), secrets, 200)
        finally:
            override.unlink(missing_ok=True)
        if ok:
            # resync the catalog with the restored containers (best effort)
            with contextlib.suppress(Exception):
                self._refresh(stack)
            self._log(
                event="update_rolled_back",
                stack=stack,
                services=names,
                actor=actor,
                result=ROLLED_BACK,
                reason=reason,
            )
            return UpdateResult(
                ROLLED_BACK, stack, reason, message, tuple(steps), tuple(names)
            )
        self._log(
            event="update_rollback_failed",
            stack=stack,
            services=names,
            actor=actor,
            result=ROLLBACK_FAILED,
            reason=why,
        )
        return UpdateResult(
            ROLLBACK_FAILED, stack, why, message, tuple(steps), tuple(names)
        )

    # -- public API -----------------------------------------------------
    def update(
        self, stack: str, actor: str, services: list[str] | None = None
    ) -> UpdateResult:
        d = self._stacks.path(stack)
        with stack_lock(d):
            prepare_dir(d / ".ritsu", self._shared)
            env_path = d / ".env"
            secrets = envfile.secret_values(
                envfile.parse_env(env_path.read_text(encoding="utf-8"))
                if env_path.exists()
                else []
            )
            steps: list[str] = []

            def scrub(exc: Exception) -> str:
                return envfile.scrub(str(exc), secrets, 300)

            try:
                before = self._record_images(stack, services)
            except ComposeError as exc:
                self._log(
                    event="update_failed",
                    stack=stack,
                    actor=actor,
                    result=FAILED,
                    reason="inspect_failed",
                )
                return UpdateResult(FAILED, stack, "inspect_failed", scrub(exc))
            self._log(
                event="update_started",
                stack=stack,
                services=sorted(before),
                actor=actor,
                result="started",
            )
            for verb, run in (("pull", self._ops.pull), ("build", self._ops.build)):
                try:
                    steps.append(verb)
                    run(stack, services)
                except ComposeError as exc:  # containers untouched so far
                    reason = f"{verb}_failed"
                    self._log(
                        event="update_failed",
                        stack=stack,
                        actor=actor,
                        result=FAILED,
                        reason=reason,
                    )
                    return UpdateResult(FAILED, stack, reason, scrub(exc), tuple(steps))
            try:
                steps.append("up")
                self._ops.up(stack, services, None)
            except ComposeError as exc:
                return self._rollback(
                    d,
                    stack,
                    services,
                    before,
                    "up_failed",
                    steps,
                    secrets,
                    actor,
                    scrub(exc),
                )
            steps.append("health")
            ok, why = self._healthy(stack, services)
            if not ok:
                return self._rollback(
                    d, stack, services, before, why, steps, secrets, actor, ""
                )
            steps.append("catalog_refresh")
            results = self._refresh(stack)
            failed = sorted(
                n for n, v in results.items() if isinstance(v, RegistrationError)
            )
            if failed:
                return self._rollback(
                    d,
                    stack,
                    services,
                    before,
                    "refresh_failed",
                    steps,
                    secrets,
                    actor,
                    f"catalog refresh failed: {', '.join(failed)}",
                )
            self._log(
                event="update_succeeded",
                stack=stack,
                services=sorted(before),
                actor=actor,
                result=OK,
            )
            return UpdateResult(
                OK,
                stack,
                steps=tuple(steps),
                catalog={n: _summary(n, v, self._pending) for n, v in results.items()},
            )
