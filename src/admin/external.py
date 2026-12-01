"""External MCP servers: servers that live on other hosts.

The file (``external_servers.toml``) is the source of truth, like compose labels
are for local stacks. External servers go through the same registration, catalog
and publication-approval path; RITSU never edits or updates them (there is no
stack to manage). Entries are turned into label-shaped services so that the same
validation applies as for compose labels.

.. code-block:: toml

    [[server]]
    name = "netbox"
    endpoint = "netbox"
    upstream = "http://upstream.example:8766/mcp"
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

# Pseudo stack name. It can never be a real stack: managed stack names must start
# with a letter or digit, so ManagedStacks (editor, updater, helper) never match it.
EXTERNAL_STACK = "@external"


class ExternalError(Exception):
    """The external servers file cannot be read as a whole."""


class ExternalServers:
    def __init__(self, path: Path) -> None:
        self._path = path

    @property
    def configured(self) -> bool:
        return self._path.exists()

    def services(self) -> dict[str, dict[str, Any]]:
        """Entries as compose-like services: ``{name: {"labels": {...}}}``."""
        if not self._path.exists():
            return {}
        try:
            data = tomllib.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ExternalError("external servers file is not valid TOML") from exc
        entries = data.get("server", [])
        if not isinstance(entries, list) or not all(
            isinstance(e, dict) for e in entries
        ):
            raise ExternalError("[[server]] must be an array of tables")
        out: dict[str, dict[str, Any]] = {}
        for i, entry in enumerate(entries):
            name = entry.get("name")
            key = name if isinstance(name, str) and name else f"entry-{i + 1}"
            if key in out:
                raise ExternalError(f"duplicate server name: {key}")
            labels = {f"ritsu.mcp.{k}": str(v) for k, v in entry.items()}
            labels.setdefault("ritsu.mcp.enable", "true")
            out[key] = {"labels": labels}
        return out
