"""Unix-socket server for the helper: JSON lines, verb whitelist, peer-uid check."""

from __future__ import annotations

import json
import os
import socket
import socketserver
import struct
from pathlib import Path
from typing import Any

from .executor import VERBS, DockerCompose, HelperError

MAX_REQUEST = 64 * 1024


def _handle(executor: DockerCompose, request: Any) -> dict[str, Any]:
    if not isinstance(request, dict) or request.get("verb") not in VERBS:
        return {"ok": False, "error": "unknown verb"}
    args = request.get("args")
    if not isinstance(args, dict):
        return {"ok": False, "error": "args must be an object"}
    try:
        result = getattr(executor, request["verb"])(**args)
    except HelperError as exc:
        return {"ok": False, "error": str(exc)}
    except TypeError:
        return {"ok": False, "error": "invalid arguments"}
    return {"ok": True, "result": result}


class HelperServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(
        self,
        socket_path: Path,
        executor: DockerCompose,
        allowed_uid: int,
        socket_mode: int = 0o600,
        socket_gid: int | None = None,
    ) -> None:
        self.executor = executor
        self.allowed_uid = allowed_uid
        socket_path.unlink(missing_ok=True)
        old = os.umask(0o177)  # socket is created owner-only
        try:
            super().__init__(str(socket_path), _Handler)
        finally:
            os.umask(old)
        # A group-accessible socket does not widen access: the peer uid is still checked.
        if socket_gid is not None:
            os.chown(socket_path, -1, socket_gid)
        os.chmod(socket_path, socket_mode)


class _Handler(socketserver.StreamRequestHandler):
    server: HelperServer

    def handle(self) -> None:
        _, uid, _ = struct.unpack(
            "3i",
            self.request.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
            ),
        )
        # Read the (bounded) request line first, even for a peer that will be refused:
        # answering and closing before the client has finished sending can reset the
        # connection and hide the reason from the client. The request is never used
        # for a refused peer.
        line = self.rfile.readline(MAX_REQUEST + 1)
        if uid != self.server.allowed_uid:
            self._send({"ok": False, "error": "peer not allowed"})
            return
        if not line or len(line) > MAX_REQUEST:
            self._send({"ok": False, "error": "request too large"})
            return
        try:
            request = json.loads(line)
        except ValueError:
            self._send({"ok": False, "error": "invalid JSON"})
            return
        self._send(_handle(self.server.executor, request))

    def _send(self, obj: dict[str, Any]) -> None:
        self.wfile.write(json.dumps(obj).encode() + b"\n")
