"""Structural regression tests for the v3-independent direct OpenCode guard.

This does not attest native enforcement, protect against configuration overrides,
or replace KAGARI's per-Task consent and isolated Work Unit checks.
"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "opencode.json"
BLOCKED = (
    "bash",
    "read",
    "glob",
    "grep",
    "list",
    "edit",
    "apply_patch",
    "task",
    "webfetch",
    "websearch",
    "skill",
    "lsp",
    "todowrite",
    "question",
    "write",
)


def config() -> dict:
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def test_direct_default_role_is_tool_free():
    data = config()
    assert data["default_agent"] == "ritsu-no-direct-execution"
    role = data["agent"]["ritsu-no-direct-execution"]
    assert role["mode"] == "primary"
    assert role["permission"]["*"] == "deny"
    assert all(role["tools"][name] is False for name in BLOCKED)


def test_root_permissions_fail_closed_and_builtin_roles_disabled():
    data = config()
    root = data["permission"]
    assert root["*"] == "deny"
    for key in ("task", "bash", "edit", "external_directory", "webfetch", "websearch"):
        assert root[key] == "deny"
    assert data["agent"]["build"]["disable"] is True
    assert data["agent"]["plan"]["disable"] is True


def test_retirement_policy_contains_only_explicit_local_guard_definitions():
    data = config()
    assert set(data) == {"$schema", "default_agent", "permission", "agent"}
    assert set(data["agent"]) == {"ritsu-no-direct-execution", "build", "plan"}
    assert "mcp" not in data
    assert "plugin" not in data
