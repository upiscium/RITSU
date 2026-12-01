"""``serve`` the admin web, or ``set-password`` (read from stdin or a prompt, never argv)."""

from __future__ import annotations

import argparse
import getpass
import sys
import threading
from pathlib import Path

from src.admin.audit import AuditLog

from .auth import CredentialError, CredentialStore
from .config import load_config
from .server import AdminWeb


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ritsu-admin-web")
    p.add_argument("--config", required=True, type=Path)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sp = sub.add_parser("set-password")
    sp.add_argument("user")
    args = p.parse_args(argv)
    cfg = load_config(args.config)
    creds = CredentialStore(cfg.credentials_file, cfg.scrypt_n)
    if args.cmd == "set-password":
        password = (
            sys.stdin.readline().rstrip("\n")
            if not sys.stdin.isatty()
            else getpass.getpass()
        )
        try:
            creds.set_password(args.user, password)
        except CredentialError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        return 0
    web = AdminWeb(cfg, creds, AuditLog(cfg.audit_dir), list)
    servers = web.make_servers()
    for srv in servers[1:]:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
