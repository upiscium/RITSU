"""Explicit registration + catalog refresh.

Persisted state is deliberately small:
* registrations: only ``name`` -> (stack, service) pointers (the *fact* of
  registration). The server definition is re-resolved from files on every use.
* catalog: derived snapshots; deleting them loses nothing (refresh rebuilds).
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.admin.perms import SharedAccess, file_perms

from .fetch import FetchError, McpFetcher
from .labels import NAME_RE, Candidate
from .snapshot import CatalogDiff, CatalogSnapshot, build_snapshot, diff_snapshots

Resolver = Callable[[str, str], Candidate]  # (stack, service) -> Candidate, from files


class RegistrationError(Exception):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def _write_atomic(path: Path, data: Any, shared: SharedAccess | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode, gid = file_perms(shared, 0o600)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        if gid is not None:  # the gateway (a different user) reads this file
            os.fchown(fd, -1, gid)
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _read(path: Path, default: Any) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Registry:
    def __init__(
        self,
        state_dir: Path,
        resolver: Resolver,
        fetcher: McpFetcher | None = None,
        reserved: frozenset[str] = frozenset(),
        shared: SharedAccess | None = None,
        now: Callable[[], str] = _now,
    ) -> None:
        self._regs = state_dir / "registrations.json"
        self._catalog = state_dir / "catalog.json"  # derived cache
        self._resolver = resolver
        self._fetcher = fetcher or McpFetcher()
        self._reserved = reserved
        self._shared = shared
        self._now = now

    # -- registration (explicit administrator action) -------------------
    def registrations(self) -> dict[str, dict[str, str]]:
        return dict(_read(self._regs, {}))

    def register(self, candidate: Candidate) -> CatalogSnapshot:
        """Fetch first; store nothing unless the server answers correctly."""
        name = candidate.name
        if not NAME_RE.fullmatch(name) or name in self._reserved:
            raise RegistrationError("invalid_or_reserved_name", name)
        regs = self.registrations()
        if name in regs:
            raise RegistrationError("already_registered", name)
        try:
            raw = self._fetcher.fetch(candidate.upstream)
        except FetchError as exc:
            raise RegistrationError(exc.code, exc.detail) from exc
        snap = build_snapshot(
            name,
            candidate.upstream,
            self._now(),
            raw,
            candidate.endpoint or None,
            candidate.identity,
        )
        regs[name] = {"stack": candidate.stack, "service": candidate.service}
        cat = self._load_catalog()
        cat[name] = snap.to_dict()
        _write_atomic(self._catalog, cat, self._shared)
        _write_atomic(self._regs, regs, self._shared)
        return snap

    def unregister(self, name: str) -> None:
        regs = self.registrations()
        if name not in regs:
            raise RegistrationError("not_registered", name)
        del regs[name]
        cat = self._load_catalog()
        cat.pop(name, None)
        _write_atomic(self._regs, regs, self._shared)
        _write_atomic(self._catalog, cat, self._shared)

    # -- catalog (derived, rebuildable) ---------------------------------
    def _load_catalog(self) -> dict[str, Any]:
        return dict(_read(self._catalog, {}))

    def get(self, name: str) -> CatalogSnapshot | None:
        d = self._load_catalog().get(name)
        return CatalogSnapshot.from_dict(d) if d else None

    def list_catalog(self) -> list[CatalogSnapshot]:
        return [
            CatalogSnapshot.from_dict(d)
            for _, d in sorted(self._load_catalog().items())
        ]

    def clear_catalog(self) -> None:
        if self._catalog.exists():
            self._catalog.unlink()

    def refresh(self, name: str) -> CatalogDiff | None:
        """Re-fetch one registered server. Returns the diff, or None if no prior
        snapshot existed (e.g. after the catalog was cleared). On failure the
        previous snapshot is kept and the error is raised."""
        reg = self.registrations().get(name)
        if reg is None:
            raise RegistrationError("not_registered", name)
        candidate = self._resolver(reg["stack"], reg["service"])
        if candidate.name != name:
            raise RegistrationError("definition_mismatch", name)
        try:
            raw = self._fetcher.fetch(candidate.upstream)
        except FetchError as exc:
            raise RegistrationError(exc.code, exc.detail) from exc
        new = build_snapshot(
            name,
            candidate.upstream,
            self._now(),
            raw,
            candidate.endpoint or None,
            candidate.identity,
        )
        old = self.get(name)
        cat = self._load_catalog()
        cat[name] = new.to_dict()
        _write_atomic(self._catalog, cat, self._shared)
        return diff_snapshots(old, new) if old else None

    def preview(self, name: str) -> tuple[CatalogSnapshot, CatalogDiff | None]:
        """Fetch the live upstream answer WITHOUT saving or publishing anything, so an
        administrator can judge it against the stored snapshot before approving."""
        reg = self.registrations().get(name)
        if reg is None:
            raise RegistrationError("not_registered", name)
        candidate = self._resolver(reg["stack"], reg["service"])
        if candidate.name != name:
            raise RegistrationError("definition_mismatch", name)
        try:
            raw = self._fetcher.fetch(candidate.upstream)
        except FetchError as exc:
            raise RegistrationError(exc.code, exc.detail) from exc
        live = build_snapshot(
            name,
            candidate.upstream,
            self._now(),
            raw,
            candidate.endpoint or None,
            candidate.identity,
        )
        old = self.get(name)
        return live, (diff_snapshots(old, live) if old else None)

    def refresh_all(self) -> dict[str, CatalogDiff | RegistrationError | None]:
        out: dict[str, CatalogDiff | RegistrationError | None] = {}
        for name in sorted(self.registrations()):
            try:
                out[name] = self.refresh(name)
            except RegistrationError as exc:
                out[name] = exc
        return out
