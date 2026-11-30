"""Catalog snapshot: a DERIVED, rebuildable cache of what a server reported.

It is not the server definition (that lives in compose files) and may be deleted
and rebuilt at any time by re-fetching.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from .fetch import RawCatalog


def canonical_hash(obj: Any) -> str:
    data = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


@dataclass(frozen=True)
class Effect:
    """Server-declared hints, with the MCP spec defaults for anything undeclared.

    Annotations are hints from the server, not guarantees. Undeclared tools are
    treated as writing (readOnlyHint=false, destructiveHint=true).
    """

    read_only: bool
    destructive: bool
    idempotent: bool
    open_world: bool

    @property
    def is_write(self) -> bool:
        return not self.read_only


def classify_effect(annotations: dict[str, Any] | None) -> Effect:
    a = annotations if isinstance(annotations, dict) else {}

    def flag(key: str, default: bool) -> bool:
        v = a.get(key)
        return v if isinstance(v, bool) else default

    return Effect(
        read_only=flag("readOnlyHint", False),
        destructive=flag("destructiveHint", True),
        idempotent=flag("idempotentHint", False),
        open_world=flag("openWorldHint", True),
    )


@dataclass(frozen=True)
class ToolEntry:
    name: str
    description: str
    input_schema: dict[str, Any]
    annotations: dict[str, Any]
    effect: Effect
    hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
            "annotations": self.annotations,
        }


def _tool(raw: dict[str, Any]) -> ToolEntry:
    raw_ann = raw.get("annotations")
    ann: dict[str, Any] = raw_ann if isinstance(raw_ann, dict) else {}
    raw_desc = raw.get("description")
    desc: str = raw_desc if isinstance(raw_desc, str) else ""
    body = {
        "name": raw["name"],
        "description": desc,
        "input_schema": raw["inputSchema"],
        "annotations": ann,
    }
    return ToolEntry(
        raw["name"],
        desc,
        raw["inputSchema"],
        ann,
        classify_effect(ann),
        canonical_hash(body),
    )


@dataclass(frozen=True)
class CatalogSnapshot:
    """DERIVED CACHE. Rebuildable by re-fetching; never the source of truth."""

    server: str
    fetched_at: str
    source: str
    protocol_version: str
    server_info: dict[str, Any]
    capabilities: dict[str, Any]
    tools: tuple[ToolEntry, ...]
    resources: tuple[dict[str, Any], ...]
    prompts: tuple[dict[str, Any], ...]
    hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": self.server,
            "fetched_at": self.fetched_at,
            "source": self.source,
            "protocol_version": self.protocol_version,
            "server_info": self.server_info,
            "capabilities": self.capabilities,
            "tools": [t.to_dict() for t in self.tools],
            "resources": list(self.resources),
            "prompts": list(self.prompts),
            "hash": self.hash,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> CatalogSnapshot:
        tools = tuple(
            _tool(
                {
                    "name": t["name"],
                    "description": t["description"],
                    "inputSchema": t["input_schema"],
                    "annotations": t["annotations"],
                }
            )
            for t in d["tools"]
        )
        return CatalogSnapshot(
            d["server"],
            d["fetched_at"],
            d["source"],
            d["protocol_version"],
            d["server_info"],
            d["capabilities"],
            tools,
            tuple(d["resources"]),
            tuple(d["prompts"]),
            d["hash"],
        )


def build_snapshot(
    server: str, source: str, fetched_at: str, raw: RawCatalog
) -> CatalogSnapshot:
    tools = tuple(sorted((_tool(t) for t in raw.tools), key=lambda t: t.name))
    resources = tuple(
        sorted(raw.resources, key=lambda r: json.dumps(r, sort_keys=True))
    )
    prompts = tuple(sorted(raw.prompts, key=lambda p: json.dumps(p, sort_keys=True)))
    # fetched_at is deliberately excluded so identical content hashes identically.
    digest = canonical_hash(
        {
            "protocol_version": raw.protocol_version,
            "server_info": raw.server_info,
            "capabilities": raw.capabilities,
            "tools": [t.hash for t in tools],
            "resources": list(resources),
            "prompts": list(prompts),
        }
    )
    return CatalogSnapshot(
        server,
        fetched_at,
        source,
        raw.protocol_version,
        raw.server_info,
        raw.capabilities,
        tools,
        resources,
        prompts,
        digest,
    )


@dataclass(frozen=True)
class CatalogDiff:
    added: tuple[str, ...]
    removed: tuple[str, ...]
    changed: tuple[tuple[str, tuple[str, ...]], ...]  # (tool, changed fields)
    other_changed: bool  # server info / capabilities / resources / prompts

    @property
    def empty(self) -> bool:
        return not (self.added or self.removed or self.changed or self.other_changed)


def diff_snapshots(old: CatalogSnapshot, new: CatalogSnapshot) -> CatalogDiff:
    o = {t.name: t for t in old.tools}
    n = {t.name: t for t in new.tools}
    changed = []
    for name in sorted(o.keys() & n.keys()):
        if o[name].hash != n[name].hash:
            fields = tuple(
                f
                for f in ("description", "input_schema", "annotations")
                if getattr(o[name], f) != getattr(n[name], f)
            )
            changed.append((name, fields))
    added = tuple(sorted(n.keys() - o.keys()))
    removed = tuple(sorted(o.keys() - n.keys()))
    other = old.hash != new.hash and not (added or removed or changed)
    return CatalogDiff(added, removed, tuple(changed), other)
