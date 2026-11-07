"""AC-CAP-05: offline MockAdapter contract proof, not a production executor.

The adapter exists only inside this test module. Registry never receives the
adapter object, invokes it, or grants permission to execute anything.
"""

import json
import os
import socket
import subprocess
import urllib.request
from dataclasses import dataclass, field

import pytest

from src.capability_registry import CapabilityDefinition, CapabilityRegistry


@dataclass
class FixedOutputMockAdapter:
    """In-memory test double; the test caller must explicitly request a response."""

    provider: str = "fixed-output-mock"
    invocations: list[str] = field(default_factory=list)

    def respond(self, item: str) -> dict[str, int]:
        self.invocations.append(item)
        return {"count": len(item)}


def offline_registry() -> CapabilityRegistry:
    registry = CapabilityRegistry()
    registry.register(
        CapabilityDefinition(
            id="inventory.inspect",
            version="1.0.0",
            provider="fixed-output-mock",
            description="Validate an offline mock inventory response",
            operation="inspect",
            effect="read",
            resource_scope=("inventory:fixture",),
            permission_scopes=("inventory:read",),
            input_schema={
                "type": "object",
                "properties": {"item": {"type": "string"}},
                "required": ["item"],
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "properties": {"count": {"type": "integer"}},
                "required": ["count"],
                "additionalProperties": False,
            },
        )
    )
    return registry


def test_contract_validation_never_invokes_mock_adapter() -> None:
    adapter = FixedOutputMockAdapter()
    registry = offline_registry()
    assert registry.list()[0].provider == adapter.provider
    assert registry.lookup("inventory.inspect", "1.0.0").provider == adapter.provider
    assert registry.validate_call("inventory.inspect", "1.0.0", {"item": "demo"}).ok
    assert registry.validate_output("inventory.inspect", "1.0.0", {"count": 4}).ok
    assert adapter.invocations == []  # Registration and both validators are inert.


@pytest.mark.parametrize(
    "arguments",
    [{}, {"item": 3}, {"item": "demo", "command": "echo unexpected"}, {"path": "/etc"}],
)
def test_invalid_arguments_do_not_invoke_mock_adapter(
    arguments: dict[str, object],
) -> None:
    adapter = FixedOutputMockAdapter()
    registry = offline_registry()
    rejected = registry.validate_call("inventory.inspect", "1.0.0", arguments)
    assert not rejected.ok
    assert rejected.error_code == "INVALID_INPUT"
    assert adapter.invocations == []


def test_only_test_caller_invokes_mock_and_validates_supplied_output() -> None:
    adapter = FixedOutputMockAdapter()
    registry = offline_registry()
    arguments = {"item": "fixture"}
    admission = registry.validate_call("inventory.inspect", "1.0.0", arguments)
    assert admission.ok
    assert adapter.invocations == []

    # Explicit test-harness invocation, NEVER Registry dispatch or authorization.
    mock_response = adapter.respond(arguments["item"])
    assert adapter.invocations == ["fixture"]
    assert mock_response == {"count": 7}

    result = registry.validate_output(
        "inventory.inspect", "1.0.0", mock_response, provenance_ref="fixture:local"
    )
    assert result.ok
    assert json.loads(result.to_json()) == {
        "ok": True,
        "value": {"count": 7},
        "error_code": None,
        "provenance_ref": "fixture:local",
    }
    assert adapter.invocations == ["fixture"]  # Result validation never re-invokes.


def test_invalid_or_disabled_mock_result_is_rejected_without_invocation() -> None:
    adapter = FixedOutputMockAdapter()
    registry = offline_registry()
    bad = registry.validate_output("inventory.inspect", "1.0.0", {"count": "seven"})
    assert not bad.ok and bad.error_code == "INVALID_INPUT"
    extra = registry.validate_output(
        "inventory.inspect", "1.0.0", {"count": 7, "command": "ignored"}
    )
    assert not extra.ok and extra.error_code == "INVALID_INPUT"
    registry.disable("inventory.inspect", "1.0.0")
    disabled = registry.validate_call("inventory.inspect", "1.0.0", {"item": "fixture"})
    assert not disabled.ok and disabled.error_code == "DISABLED"
    assert (
        registry.validate_output("inventory.inspect", "1.0.0", {"count": 7}).error_code
        == "DISABLED"
    )
    assert adapter.invocations == []


def test_mock_adapter_proof_is_offline_without_network_or_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def deny_external(*args: object, **kwargs: object) -> None:
        raise AssertionError("AC-CAP-05 attempted external network/process I/O")

    monkeypatch.setattr(socket, "create_connection", deny_external)
    monkeypatch.setattr(socket, "getaddrinfo", deny_external)
    monkeypatch.setattr(socket.socket, "connect", deny_external)
    monkeypatch.setattr(subprocess, "Popen", deny_external)
    monkeypatch.setattr(urllib.request, "urlopen", deny_external)
    monkeypatch.setattr(os, "system", deny_external)

    registry = offline_registry()
    adapter = FixedOutputMockAdapter()
    arguments = {"item": "https://example.invalid/fixture"}
    assert registry.validate_call("inventory.inspect", "1.0.0", arguments).ok
    assert adapter.invocations == []
    response = adapter.respond(arguments["item"])
    assert registry.validate_output("inventory.inspect", "1.0.0", response).ok
    assert adapter.invocations == [arguments["item"]]
