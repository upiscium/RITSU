from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from src.netutil import Network, parse_networks

# Names that must never be registered as MCP servers (admin UI / API / probes).
RESERVED_NAMES = frozenset({"admin", "api", "health", "healthz", "static", "ui"})


@dataclass(frozen=True)
class GatewayConfig:
    allowed_hosts: frozenset[str]
    state_dir: Path
    auth_db: Path
    access_log_dir: Path
    allowed_origins: frozenset[str] = frozenset()
    bind: str = "0.0.0.0"
    port: int = 8080
    retention_days: int = 90
    connect_timeout: float = 5.0
    read_timeout: float = 30.0
    upstream_limit: int = 16
    # Sessions expire when idle and the table is bounded (a client that opens a session per
    # call and never sends DELETE cannot grow the gateway without limit).
    session_idle: float = 1800.0
    session_max: int = 10_000
    session_max_per_client: int = 1_000
    # Optional status file for the admin plane (written by the gateway, read by the admin).
    status_file: Path | None = None
    status_interval: float = 5.0
    status_group: str | None = None
    max_body: int = 1024 * 1024
    # Sources in these ranges (e.g. the LAN, which is not encrypted) must arrive over HTTPS,
    # i.e. through a trusted TLS-terminating proxy. The tailnet is already encrypted.
    https_required_cidrs: tuple[Network, ...] = ()
    trusted_proxies: tuple[Network, ...] = ()
    extra: dict[str, str] = field(default_factory=dict)


def load_config(path: Path) -> GatewayConfig:
    data = tomllib.loads(path.read_text(encoding="utf-8"))["gateway"]
    return GatewayConfig(
        allowed_hosts=frozenset(h.lower() for h in data["allowed_hosts"]),
        allowed_origins=frozenset(o.lower() for o in data.get("allowed_origins", [])),
        state_dir=Path(data["state_dir"]),
        auth_db=Path(data["auth_db"]),
        access_log_dir=Path(data["access_log_dir"]),
        bind=data.get("bind", "0.0.0.0"),
        port=int(data.get("port", 8080)),
        retention_days=int(data.get("retention_days", 90)),
        connect_timeout=float(data.get("connect_timeout", 5.0)),
        read_timeout=float(data.get("read_timeout", 30.0)),
        upstream_limit=int(data.get("upstream_limit", 16)),
        session_idle=float(data.get("session_idle", 1800)),
        session_max=int(data.get("session_max", 10_000)),
        session_max_per_client=int(data.get("session_max_per_client", 1_000)),
        status_file=Path(data["status_file"]) if data.get("status_file") else None,
        status_interval=float(data.get("status_interval", 5.0)),
        status_group=data.get("status_group"),
        max_body=int(data.get("max_body", 1024 * 1024)),
        https_required_cidrs=parse_networks(data.get("https_required_cidrs", [])),
        trusted_proxies=parse_networks(data.get("trusted_proxies", [])),
    )
