from __future__ import annotations

import ipaddress
import tomllib
from dataclasses import dataclass
from pathlib import Path

Network = ipaddress.IPv4Network | ipaddress.IPv6Network
Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def _networks(items: list[str]) -> tuple[Network, ...]:
    return tuple(ipaddress.ip_network(i, strict=False) for i in items)


@dataclass(frozen=True)
class WebConfig:
    binds: tuple[tuple[str, int], ...]  # tailnet-side and LAN-side addresses
    allowed_hosts: frozenset[str]
    allowed_cidrs: tuple[Network, ...]  # source addresses allowed at all
    credentials_file: Path
    audit_dir: Path
    # Sources from these ranges (e.g. the LAN, which is not encrypted) must arrive over
    # HTTPS, i.e. through a trusted TLS-terminating proxy.
    https_required_cidrs: tuple[Network, ...] = ()
    trusted_proxies: tuple[Network, ...] = ()
    session_idle: float = 1800.0
    session_absolute: float = 28800.0
    max_failures: int = 5
    failure_window: float = 900.0
    scrypt_n: int = 2**15


def load_config(path: Path) -> WebConfig:
    d = tomllib.loads(path.read_text(encoding="utf-8"))["admin_web"]
    binds = []
    for b in d["binds"]:
        host, _, port = b.rpartition(":")
        binds.append((host, int(port)))
    return WebConfig(
        binds=tuple(binds),
        allowed_hosts=frozenset(h.lower() for h in d["allowed_hosts"]),
        allowed_cidrs=_networks(d["allowed_cidrs"]),
        credentials_file=Path(d["credentials_file"]),
        audit_dir=Path(d["audit_dir"]),
        https_required_cidrs=_networks(d.get("https_required_cidrs", [])),
        trusted_proxies=_networks(d.get("trusted_proxies", [])),
        session_idle=float(d.get("session_idle", 1800)),
        session_absolute=float(d.get("session_absolute", 28800)),
        max_failures=int(d.get("max_failures", 5)),
        failure_window=float(d.get("failure_window", 900)),
        scrypt_n=int(d.get("scrypt_n", 2**15)),
    )
