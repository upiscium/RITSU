"""Safe editing of a managed stack's compose.yml / .env.

Nothing touches the active files unless the candidate passes every check:
.env parse, ``docker compose config`` (via the Runner), and the compose policy.
Edits and applies are audited with key NAMES only, never values.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from . import envfile
from .locks import StackBusy, stack_lock  # noqa: F401  (StackBusy is re-exported)
from .perms import SharedAccess, file_perms, prepare_dir
from .policy import validate_compose
from .stacks import ManagedStacks
from .versions import VersionStore

COMPOSE_NAMES = (
    "compose.yml",
    "compose.yaml",
    "docker-compose.yml",
    "docker-compose.yaml",
)
AUDIT_FIELDS = frozenset(
    {"event", "stack", "version", "actor", "changed_keys", "result", "reason"}
)


class ComposeError(Exception):
    """Raised by a Runner when ``docker compose config`` rejects the files."""


class ComposeRunner(Protocol):
    def config(
        self,
        stack_dir: Path,
        compose_file: Path,
        env_file: Path | None,
        *,
        interpolate: bool,
    ) -> dict[str, Any]:
        """Return ``docker compose config --format json`` for the given files."""
        ...


class StaleProposal(Exception):
    pass


class InvalidProposal(Exception):
    pass


@dataclass(frozen=True)
class StackView:
    compose_text: str = field(repr=False)
    env_masked: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Proposal:
    stack: str
    ok: bool
    errors: tuple[str, ...]
    changes: envfile.ChangeSet
    compose_changed: bool
    compose_text: str = field(repr=False, default="")
    env_text: str = field(repr=False, default="")
    base: tuple[str, str] = ("", "")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _atomic_write(path: Path, text: str, mode: int, gid: int | None = None) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        if gid is not None:
            os.fchown(fd, -1, gid)
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


class StackEditor:
    def __init__(
        self,
        stacks: ManagedStacks,
        runner: ComposeRunner,
        audit: Callable[[dict[str, Any]], None] | None = None,
        keep_versions: int = 10,
        shared: SharedAccess | None = None,
    ) -> None:
        self._stacks = stacks
        self._runner = runner
        self._audit = audit or (lambda event: None)
        self._keep = keep_versions
        self._shared = shared

    # -- helpers --------------------------------------------------------
    def _log(self, **fields: Any) -> None:
        extra = set(fields) - AUDIT_FIELDS
        if extra:
            raise ValueError(f"fields not allowed in audit: {sorted(extra)}")
        self._audit(fields)

    @staticmethod
    def _compose_path(stack_dir: Path) -> Path:
        for name in COMPOSE_NAMES:
            if (stack_dir / name).exists():
                return stack_dir / name
        return stack_dir / "compose.yml"

    def _read(self, stack_dir: Path) -> tuple[str, str]:
        cp, ep = self._compose_path(stack_dir), stack_dir / ".env"
        return (
            cp.read_text(encoding="utf-8") if cp.exists() else "",
            ep.read_text(encoding="utf-8") if ep.exists() else "",
        )

    @staticmethod
    def _lock(stack_dir: Path) -> AbstractContextManager[None]:
        return stack_lock(stack_dir)

    # -- public API -----------------------------------------------------
    def view(self, stack: str) -> StackView:
        d = self._stacks.path(stack)
        compose, env = self._read(d)
        return StackView(compose, tuple(envfile.masked_view(envfile.parse_env(env))))

    def versions(self, stack: str) -> list[str]:
        return VersionStore(self._stacks.path(stack), self._keep).list()

    def propose(
        self,
        stack: str,
        *,
        compose_text: str | None = None,
        env_edits: Mapping[str, str | None] | None = None,
    ) -> Proposal:
        d = self._stacks.path(stack)
        cur_compose, cur_env = self._read(d)
        errors: list[str] = []
        try:
            old_lines = envfile.parse_env(cur_env)
            new_lines = envfile.apply_edits(old_lines, env_edits or {})
        except envfile.EnvError as exc:
            return Proposal(stack, False, (f"env: {exc}",), envfile.ChangeSet(), False)
        new_env = envfile.render(new_lines) if env_edits else cur_env
        new_compose = cur_compose if compose_text is None else compose_text
        changes = envfile.diff(old_lines, new_lines)
        errors += self._validate(d, new_compose, new_env, new_lines)
        return Proposal(
            stack,
            not errors,
            tuple(errors),
            changes,
            new_compose != cur_compose,
            new_compose,
            new_env,
            (_sha(cur_compose), _sha(cur_env)),
        )

    def _validate(
        self, d: Path, compose_text: str, env_text: str, lines: list[envfile.Line]
    ) -> list[str]:
        secrets = envfile.secret_values(lines)
        cand = d / ".ritsu" / "candidate"
        prepare_dir(d / ".ritsu", self._shared)
        prepare_dir(cand, self._shared)
        cp, ep = cand / self._compose_path(d).name, cand / ".env"
        mode, gid = file_perms(
            self._shared, 0o600
        )  # the helper must read the candidate
        try:
            _atomic_write(cp, compose_text, mode, gid)
            _atomic_write(ep, env_text, mode, gid)
            try:
                config = self._runner.config(d, cp, ep, interpolate=True)
            except ComposeError as exc:
                return [f"compose: {envfile.scrub(str(exc), secrets)}"]
            violations = validate_compose(config, d)
            return [
                f"policy: {v.rule} in service {v.service}"
                + (f" ({v.detail})" if v.detail else "")
                for v in violations
            ]
        finally:
            for p in (cp, ep):
                p.unlink(missing_ok=True)
            try:
                cand.rmdir()
            except OSError:
                pass

    def apply(self, proposal: Proposal, actor: str) -> str:
        if not proposal.ok:
            raise InvalidProposal("proposal did not pass validation")
        d = self._stacks.path(proposal.stack)
        with self._lock(d):
            cur_compose, cur_env = self._read(d)
            if (_sha(cur_compose), _sha(cur_env)) != proposal.base:
                raise StaleProposal(proposal.stack)
            vid = VersionStore(d, self._keep).save(cur_compose, cur_env)
            cp, ep = self._compose_path(d), d / ".env"
            c_mode, gid = file_perms(self._shared, 0o644 if cp.exists() else 0o600)
            e_mode, _ = file_perms(self._shared, 0o600)
            try:
                _atomic_write(cp, proposal.compose_text, c_mode, gid)
                _atomic_write(ep, proposal.env_text, e_mode, gid)
            except BaseException:
                _atomic_write(cp, cur_compose, c_mode, gid)
                _atomic_write(ep, cur_env, e_mode, gid)
                raise
        self._log(
            event="stack_edit_applied",
            stack=proposal.stack,
            version=vid,
            actor=actor,
            changed_keys=list(proposal.changes.keys),
            result="ok",
        )
        return vid

    def rollback(self, stack: str, version_id: str, actor: str) -> str:
        d = self._stacks.path(stack)
        try:
            ver = VersionStore(d, self._keep).load(version_id)
        except KeyError:
            raise InvalidProposal("unknown version") from None
        lines = envfile.parse_env(ver.env_text)
        cur_compose, cur_env = self._read(d)
        errors = self._validate(d, ver.compose_text, ver.env_text, lines)
        if errors:
            self._log(
                event="stack_rollback",
                stack=stack,
                version=version_id,
                actor=actor,
                result="rejected",
                reason="validation",
            )
            raise InvalidProposal("; ".join(errors))
        proposal = Proposal(
            stack,
            True,
            (),
            envfile.diff(envfile.parse_env(cur_env), lines),
            ver.compose_text != cur_compose,
            ver.compose_text,
            ver.env_text,
            (_sha(cur_compose), _sha(cur_env)),
        )
        new_vid = self.apply(proposal, actor)
        self._log(
            event="stack_rollback",
            stack=stack,
            version=version_id,
            actor=actor,
            result="ok",
        )
        return new_vid
