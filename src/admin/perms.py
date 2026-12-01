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
import stat
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SharedAccess:
    group: str | None = None
    file_mode: int = 0o640
    # No special bits: the admin web unit sets RestrictSUIDSGID=yes, which forbids chmod
    # with setuid/setgid (EPERM). The group is applied explicitly, so setgid is not needed.
    dir_mode: int = 0o750

    def gid(self) -> int | None:
        return grp.getgrnam(self.group).gr_gid if self.group else None


def file_perms(access: SharedAccess | None, default: int) -> tuple[int, int | None]:
    """(mode, gid) for a file the helper must read."""
    if access is None or access.group is None:
        return default, None
    return access.file_mode, access.gid()


def prepare_dir(path: Path, access: SharedAccess | None) -> None:
    """Create ``path`` if needed and apply the owner-only or shared directory mode.

    Only the permission bits are managed (never setuid/setgid), and nothing is changed
    when it is already right.
    """
    shared = access is not None and access.group is not None
    path.mkdir(exist_ok=True, mode=0o750 if shared else 0o700)
    st = path.stat()
    if shared:
        assert access is not None
        gid = access.gid()
        if gid is not None and st.st_gid != gid:
            os.chown(path, -1, gid)
        wanted = access.dir_mode & 0o777
    else:
        wanted = 0o700
    if stat.S_IMODE(st.st_mode) & 0o777 != wanted:
        # chmod would drop a setgid bit inherited from the parent; that is fine, the group
        # of everything we create inside is set explicitly.
        os.chmod(path, wanted)
