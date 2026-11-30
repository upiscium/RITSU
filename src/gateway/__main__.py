from __future__ import annotations

import argparse
from pathlib import Path

from src.client_auth.service import AuthService

from .config import load_config
from .server import Gateway, StateResolver


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ritsu-gateway")
    p.add_argument("--config", required=True, type=Path)
    cfg = load_config(p.parse_args(argv).config)
    gw = Gateway(cfg, AuthService(cfg.auth_db), StateResolver(cfg.state_dir))
    srv = gw.make_server()
    print(f"listening on {cfg.bind}:{srv.server_address[1]}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
