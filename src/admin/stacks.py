"""Managed stacks: only names listed in configuration are visible or editable."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")


class NotManaged(Exception):
    pass


class ManagedStacks:
    def __init__(self, root: Path, names: Iterable[str]) -> None:
        self._root = root
        self._names = frozenset(names)

    def _resolve(self, name: str) -> Path | None:
        if name not in self._names or not _NAME_RE.fullmatch(name):
            return None
        path = self._root / name
        real_root = os.path.realpath(self._root)
        real = os.path.realpath(path)
        if not path.is_dir() or os.path.commonpath([real, real_root]) != real_root:
            return None  # missing, or a symlink escaping the stacks root
        return path

    def list(self) -> list[str]:
        return sorted(n for n in self._names if self._resolve(n) is not None)

    def path(self, name: str) -> Path:
        p = self._resolve(name)
        if p is None:
            raise NotManaged(name)
        return p
