"""Version history of a stack's compose.yml and .env (owner-only files)."""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path


@dataclass(frozen=True)
class Version:
    id: str
    compose_text: str = field(repr=False)
    env_text: str = field(repr=False)


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


class VersionStore:
    def __init__(
        self,
        stack_dir: Path,
        keep: int = 10,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._dir = stack_dir / ".ritsu" / "versions"
        self._keep = keep
        self._now = now

    def save(self, compose_text: str, env_text: str) -> str:
        # Never reset the parent: it may be group-traversable for the helper.
        self._dir.parent.mkdir(exist_ok=True, mode=0o700)
        self._dir.mkdir(exist_ok=True, mode=0o700)
        os.chmod(self._dir, 0o700)
        stamp = self._now().strftime("%Y%m%dT%H%M%SZ")
        n = 1
        while (self._dir / f"{stamp}-{n:04d}").exists():
            n += 1
        vid = f"{stamp}-{n:04d}"
        d = self._dir / vid
        d.mkdir(mode=0o700)
        _write_private(d / "compose.yml", compose_text)
        _write_private(d / ".env", env_text)
        self._prune()
        return vid

    def list(self) -> list[str]:
        if not self._dir.exists():
            return []
        return sorted(p.name for p in self._dir.iterdir() if p.is_dir())

    def load(self, vid: str) -> Version:
        if vid not in self.list():
            raise KeyError(vid)
        d = self._dir / vid
        return Version(
            vid,
            (d / "compose.yml").read_text(encoding="utf-8"),
            (d / ".env").read_text(encoding="utf-8"),
        )

    def _prune(self) -> None:
        for vid in self.list()[: -self._keep]:
            shutil.rmtree(self._dir / vid)
