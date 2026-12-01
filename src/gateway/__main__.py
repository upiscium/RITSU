from __future__ import annotations

import argparse
import sys
from pathlib import Path

from src.client_auth.service import AuthService
from src.client_auth.store import StoreUnavailable

from .config import load_config
from .server import Gateway, StateResolver


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ritsu-gateway")
    p.add_argument("--config", required=True, type=Path)
    cfg = load_config(p.parse_args(argv).config)
    try:
        # The gateway only reads: the admin plane is the sole writer of this database.
        auth = AuthService(cfg.auth_db, read_only=True)
    except StoreUnavailable as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    gw = Gateway(cfg, auth, StateResolver(cfg.state_dir))
    srv = gw.make_server()
    print(f"listening on {cfg.bind}:{srv.server_address[1]}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
