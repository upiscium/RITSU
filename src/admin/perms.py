"""File sharing between the admin web process and the docker helper.

The editor runs as the web user and writes the files that ``docker compose`` (run by
the helper, a different user) must read: the active compose file and ``.env``, the
validation candidate, and the rollback override. With ``SharedAccess`` those files
are group-readable by the helper's group (the directories are setgid and
group-traversable). Everything else (versions, the lock) stays owner-only. Without
it (the default) all files remain owner-only.
"""

from __future__ import annotations

import grp
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SharedAccess:
    group: str | None = None
    file_mode: int = 0o640
    dir_mode: int = 0o2750

    def gid(self) -> int | None:
        return grp.getgrnam(self.group).gr_gid if self.group else None


def file_perms(access: SharedAccess | None, default: int) -> tuple[int, int | None]:
    """(mode, gid) for a file the helper must read."""
    if access is None or access.group is None:
        return default, None
    return access.file_mode, access.gid()


def prepare_dir(path: Path, access: SharedAccess | None) -> None:
    """Create ``path`` if needed and apply the owner-only or shared directory mode."""
    path.mkdir(exist_ok=True, mode=0o700)
    if access is None or access.group is None:
        os.chmod(path, 0o700)
        return
    os.chown(path, -1, access.gid() or -1)
    os.chmod(path, access.dir_mode)
