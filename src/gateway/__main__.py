from __future__ import annotations

import argparse
import grp
import sys
from pathlib import Path

from src.client_auth.service import AuthService
from src.client_auth.store import StoreUnavailable

from .config import GatewayConfig, load_config
from .server import Gateway, StateResolver
from .status import StatusWriter


def _start_status(cfg: GatewayConfig, gw: Gateway) -> StatusWriter | None:
    if cfg.status_file is None:
        return None
    gid = grp.getgrnam(cfg.status_group).gr_gid if cfg.status_group else None
    writer = StatusWriter(
        gw.upstreams.status, cfg.status_file, cfg.status_interval, gid=gid
    )
    writer.start()
    return writer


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
    status = _start_status(cfg, gw)
    print(f"listening on {cfg.bind}:{srv.server_address[1]}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if status is not None:
            status.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
