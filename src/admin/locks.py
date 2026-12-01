"""Per-stack exclusive lock shared by editing and updating."""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class StackBusy(Exception):
    pass


@contextmanager
def stack_lock(stack_dir: Path) -> Iterator[None]:
    meta = stack_dir / ".ritsu"
    meta.mkdir(exist_ok=True, mode=0o700)
    fd = os.open(meta / "lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise StackBusy(stack_dir.name) from None
        yield
    finally:
        os.close(fd)
