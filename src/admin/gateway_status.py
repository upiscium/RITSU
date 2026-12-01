"""Read the gateway's status file (admin side). Anything unexpected is "unavailable"."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_NUMBER_KEYS = ("in_flight", "last_ok", "last_error", "consecutive_failures")
_STRING_KEYS = ("last_error_kind",)


@dataclass(frozen=True)
class GatewayStatus:
    state: str  # ok | stale | unavailable
    generated_at: float | None = None
    upstreams: dict[str, dict[str, Any]] = field(default_factory=dict)


def _clean(value: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in _NUMBER_KEYS:
        v = value.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = v
        elif v is None:
            out[k] = None
    for k in _STRING_KEYS:
        v = value.get(k)
        out[k] = v[:40] if isinstance(v, str) else None
    return out


def read_gateway_status(path: Path, now: float, max_age: float = 30.0) -> GatewayStatus:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        generated = data["generated_at"]
        upstreams = data["upstreams"]
        if isinstance(generated, bool) or not isinstance(generated, (int, float)):
            raise TypeError
        if not isinstance(upstreams, dict):
            raise TypeError
        cleaned = {
            str(name): _clean(v) for name, v in upstreams.items() if isinstance(v, dict)
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return GatewayStatus("unavailable")
    state = "ok" if now - generated <= max_age else "stale"
    return GatewayStatus(state, float(generated), cleaned)
