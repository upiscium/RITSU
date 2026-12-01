"""Client address and transport as seen through (optional) trusted proxies."""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable

Network = ipaddress.IPv4Network | ipaddress.IPv6Network
Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def parse_networks(items: Iterable[str]) -> tuple[Network, ...]:
    return tuple(ipaddress.ip_network(i, strict=False) for i in items)


def in_networks(addr: Address, nets: tuple[Network, ...]) -> bool:
    return any(addr in n for n in nets)


def effective_client(
    peer: str, forwarded_for: str, forwarded_proto: str, trusted: tuple[Network, ...]
) -> tuple[Address, bool]:
    """(client address, arrived over HTTPS).

    ``X-Forwarded-*`` are honoured only when the TCP peer is a trusted proxy;
    from anyone else they are ignored, so they cannot be forged.
    """
    addr = ipaddress.ip_address(peer)
    if not in_networks(addr, trusted):
        return addr, False
    https = forwarded_proto.lower() == "https"
    last = forwarded_for.split(",")[-1].strip() if forwarded_for else ""
    try:
        return ipaddress.ip_address(last or peer), https
    except ValueError:
        return addr, https
