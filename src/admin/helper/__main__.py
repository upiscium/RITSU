from __future__ import annotations

import argparse
import grp
import pwd
import tomllib
from pathlib import Path

from src.admin.stacks import ManagedStacks

from .executor import DockerCompose
from .server import HelperServer


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ritsu-admin-helper")
    p.add_argument("--config", required=True, type=Path)
    cfg = tomllib.loads(p.parse_args(argv).config.read_text(encoding="utf-8"))["helper"]
    stacks = ManagedStacks(Path(cfg["stacks_root"]), cfg["managed_stacks"])
    gid = grp.getgrnam(cfg["socket_group"]).gr_gid if cfg.get("socket_group") else None
    # The peer allowed to connect: a user name (resolved here, so configuration does not
    # depend on a numeric uid that differs per host) or, for tests, a numeric uid.
    if "allowed_user" in cfg:
        allowed_uid = pwd.getpwnam(cfg["allowed_user"]).pw_uid
    else:
        allowed_uid = int(cfg["allowed_uid"])
    srv = HelperServer(
        Path(cfg["socket"]),
        DockerCompose(stacks),
        allowed_uid,
        int(str(cfg.get("socket_mode", "0600")), 8),
        gid,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
