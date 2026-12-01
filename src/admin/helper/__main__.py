from __future__ import annotations

import argparse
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
    srv = HelperServer(
        Path(cfg["socket"]), DockerCompose(stacks), int(cfg["allowed_uid"])
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
