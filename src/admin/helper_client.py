"""Web-side client for the helper. Implements ``ComposeRunner``.

This module must never run docker itself: it only speaks to the helper over a
unix socket (a test enforces that no web-side module imports ``subprocess``).
"""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

from .editor import ComposeError

MAX_RESPONSE = 16 * 1024 * 1024


class HelperClient:
    def __init__(self, socket_path: Path, timeout: float = 1900.0) -> None:
        self._path = str(socket_path)
        self._timeout = timeout

    def _call(self, verb: str, **args: Any) -> Any:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(self._timeout)
                s.connect(self._path)
                s.sendall(json.dumps({"verb": verb, "args": args}).encode() + b"\n")
                with s.makefile("rb") as f:
                    line = f.readline(MAX_RESPONSE)
        except OSError:
            raise ComposeError("helper unavailable") from None
        try:
            resp = json.loads(line)
        except ValueError:
            raise ComposeError("helper returned invalid data") from None
        if not isinstance(resp, dict) or not resp.get("ok"):
            raise ComposeError(
                str(resp.get("error", "helper error"))
                if isinstance(resp, dict)
                else "helper error"
            )
        return resp.get("result")

    # ComposeRunner
    def config(
        self,
        stack_dir: Path,
        compose_file: Path,
        env_file: Path | None,
        *,
        interpolate: bool,
    ) -> dict[str, Any]:
        result = self._call(
            "config",
            stack=stack_dir.name,
            compose_file=str(compose_file),
            env_file=str(env_file) if env_file else None,
            interpolate=interpolate,
        )
        if not isinstance(result, dict):
            raise ComposeError("helper returned unexpected data")
        return result

    def ps(self, stack: str) -> list[dict[str, Any]]:
        return self._call("ps", stack=stack)  # type: ignore[no-any-return]

    def images(self, stack: str) -> list[dict[str, Any]]:
        return self._call("images", stack=stack)  # type: ignore[no-any-return]

    def logs(self, stack: str, service: str | None = None, tail: int = 200) -> str:
        return self._call("logs", stack=stack, service=service, tail=tail)  # type: ignore[no-any-return]

    def pull(self, stack: str, services: list[str] | None = None) -> str:
        return self._call("pull", stack=stack, services=services)  # type: ignore[no-any-return]

    def build(self, stack: str, services: list[str] | None = None) -> str:
        return self._call("build", stack=stack, services=services)  # type: ignore[no-any-return]

    def up(
        self,
        stack: str,
        services: list[str] | None = None,
        override_file: str | None = None,
    ) -> str:
        return self._call(
            "up", stack=stack, services=services, override_file=override_file
        )  # type: ignore[no-any-return]

    def stop(self, stack: str, services: list[str] | None = None) -> str:
        return self._call("stop", stack=stack, services=services)  # type: ignore[no-any-return]

    def restart(self, stack: str, services: list[str] | None = None) -> str:
        return self._call("restart", stack=stack, services=services)  # type: ignore[no-any-return]

    def down(self, stack: str) -> str:
        return self._call("down", stack=stack)  # type: ignore[no-any-return]

    def stats(self, stack: str) -> list[dict[str, Any]]:
        return self._call("stats", stack=stack)  # type: ignore[no-any-return]

    def config_active(self, stack: str, *, interpolate: bool) -> dict[str, Any]:
        """``docker compose config`` of the stack's active compose file."""
        result = self._call("config", stack=stack, interpolate=interpolate)
        if not isinstance(result, dict):
            raise ComposeError("helper returned unexpected data")
        return result
