"""Build the stack screens from configuration. Returns None when stack management is
not configured (the screens are then disabled)."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from src.admin.discovery import Discovery
from src.admin.editor import StackEditor
from src.admin.external import ExternalServers
from src.admin.helper_client import HelperClient
from src.admin.perms import SharedAccess
from src.admin.stacks import ManagedStacks
from src.admin.update import Updater, make_stack_refresher
from src.client_auth.service import AuthService
from src.gateway.config import RESERVED_NAMES
from src.mcp_catalog.fetch import McpFetcher
from src.mcp_catalog.registry import Registry

from .catalog_ui import CatalogUI
from .config import WebConfig
from .stacks_ui import StacksUI


def build_stacks_ui(
    cfg: WebConfig,
    audit: Callable[[dict[str, Any]], None],
    clock: Callable[[], float] = time.time,
) -> StacksUI | None:
    if cfg.stacks_root is None or cfg.helper_socket is None or cfg.state_dir is None:
        return None
    stacks = ManagedStacks(cfg.stacks_root, cfg.managed_stacks)
    client = HelperClient(cfg.helper_socket)
    shared = SharedAccess(group=cfg.file_group) if cfg.file_group else None
    holder: list[Discovery] = []
    state = SharedAccess(group=cfg.state_group) if cfg.state_group else None
    registry = Registry(
        cfg.state_dir,
        lambda stack, service: holder[0].resolver(stack, service),
        McpFetcher(),
        reserved=RESERVED_NAMES,
        shared=state,
    )
    external = (
        ExternalServers(cfg.external_servers_file)
        if cfg.external_servers_file
        else None
    )
    holder.append(Discovery(stacks, client, registry, external))
    auth = AuthService(cfg.auth_db, shared=state) if cfg.auth_db else None

    def pending(server: str) -> list[str]:
        snap = registry.get(server)
        return auth.pending_tools(snap) if auth is not None and snap is not None else []

    editor = StackEditor(stacks, client, audit, shared=shared)
    updater = Updater(
        stacks,
        client,
        make_stack_refresher(registry),
        audit,
        pending_tools=pending,
        health_timeout=cfg.health_timeout,
        shared=shared,
    )
    return StacksUI(stacks, editor, updater, client, clock, audit)


def build_catalog_ui(
    cfg: WebConfig,
    audit: Callable[[dict[str, Any]], None],
    clock: Callable[[], float] = time.time,
) -> CatalogUI | None:
    """Catalog, client and status screens. They need the registry state, the auth
    database and the helper (to read compose labels); without them they are disabled."""
    needed = (cfg.stacks_root, cfg.helper_socket, cfg.state_dir, cfg.auth_db)
    if any(v is None for v in needed):
        return None
    assert cfg.stacks_root and cfg.helper_socket and cfg.state_dir and cfg.auth_db
    stacks = ManagedStacks(cfg.stacks_root, cfg.managed_stacks)
    client = HelperClient(cfg.helper_socket)
    holder: list[Discovery] = []
    state = SharedAccess(group=cfg.state_group) if cfg.state_group else None
    registry = Registry(
        cfg.state_dir,
        lambda stack, service: holder[0].resolver(stack, service),
        McpFetcher(),
        reserved=RESERVED_NAMES,
        shared=state,
    )
    external = (
        ExternalServers(cfg.external_servers_file)
        if cfg.external_servers_file
        else None
    )
    discovery = Discovery(stacks, client, registry, external)
    holder.append(discovery)
    auth = AuthService(cfg.auth_db, shared=state)
    return CatalogUI(discovery, registry, auth, cfg.gateway_status_file, clock, audit)
