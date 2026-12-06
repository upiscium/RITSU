"""Registration candidates declared by compose labels (``ritsu.mcp.*``).

A candidate is only a declaration. Nothing is registered or published until an
administrator explicitly registers it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

PREFIX = "ritsu.mcp."
KEY_ENABLE = PREFIX + "enable"
KEY_NAME = PREFIX + "name"
KEY_ENDPOINT = PREFIX + "endpoint"
KEY_UPSTREAM = PREFIX + "upstream"
KEY_HEALTH = PREFIX + "health"
KEY_IDENTITY = PREFIX + "identity"
_KNOWN = {KEY_ENABLE, KEY_NAME, KEY_ENDPOINT, KEY_UPSTREAM, KEY_HEALTH, KEY_IDENTITY}
# The only identity mode: send the authenticated client_id to this upstream as a header.
IDENTITY_HEADER = "header"

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_ENDPOINT_RE = re.compile(r"^[A-Za-z0-9._~-]+(/[A-Za-z0-9._~-]+)*$")


class LabelError(ValueError):
    """The labels are present but invalid. Never silently ignored."""


@dataclass(frozen=True)
class Candidate:
    stack: str
    service: str
    name: str
    endpoint: str
    upstream: str
    health: str | None = None
    # "header" = the upstream opted in to receive the authenticated client_id (X-Ritsu-Client).
    identity: str | None = None


def parse_candidate(
    stack: str, service: str, labels: dict[str, str]
) -> Candidate | None:
    """Return a Candidate, or None when the service is not a candidate."""
    if labels.get(KEY_ENABLE) != "true":
        return None
    unknown = sorted(k for k in labels if k.startswith(PREFIX) and k not in _KNOWN)
    if unknown:
        raise LabelError(f"unknown label(s): {', '.join(unknown)}")
    for key in (KEY_NAME, KEY_ENDPOINT, KEY_UPSTREAM):
        if not labels.get(key):
            raise LabelError(f"missing label: {key}")
    name = labels[KEY_NAME]
    if not NAME_RE.fullmatch(name):
        raise LabelError(f"invalid server name: {name!r}")
    endpoint = labels[KEY_ENDPOINT].strip("/")
    if not _ENDPOINT_RE.fullmatch(endpoint) or ".." in endpoint.split("/"):
        raise LabelError(f"invalid endpoint: {labels[KEY_ENDPOINT]!r}")
    upstream = labels[KEY_UPSTREAM]
    parts = urlsplit(upstream)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise LabelError("upstream must be an http(s) URL (Streamable HTTP only)")
    if parts.username or parts.password:
        raise LabelError("upstream must not embed credentials")
    identity = labels.get(KEY_IDENTITY)
    if identity is not None and identity != IDENTITY_HEADER:
        raise LabelError(f'invalid {KEY_IDENTITY}: {identity!r} (only "header")')
    return Candidate(
        stack, service, name, endpoint, upstream, labels.get(KEY_HEALTH), identity
    )
