import math
import socket
import subprocess

import pytest

from src.capability_registry import (
    CapabilityDefinition,
    CapabilityRegistry,
    RegistryError,
)


def definition(version="1.0.0"):
    return CapabilityDefinition(
        "inventory.inspect",
        version,
        "mock",
        "Inspect fixed inventory",
        "inspect",
        "read",
        ("inventory:demo",),
        ("inventory:read",),
        {
            "type": "object",
            "properties": {"item": {"type": "string"}},
            "required": ["item"],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {"count": {"type": "integer"}},
            "required": ["count"],
            "additionalProperties": False,
        },
    )


def test_versions_coexist_list_and_lookup():
    registry = CapabilityRegistry()
    registry.register(definition())
    registry.register(definition("2.0.0"))
    assert len(registry.list()) == 2
    assert registry.lookup("inventory.inspect", "2.0.0").version == "2.0.0"


@pytest.mark.parametrize("version", ["01.0.0", "1.02.0", "1.0.03", "١.0.0"])
def test_definition_rejects_invalid_version_components(version):
    with pytest.raises(RegistryError, match="semantic version"):
        definition(version)


def test_definition_accepts_zero_and_multidigit_version_components():
    assert definition("0.0.0").version == "0.0.0"
    assert definition("10.20.300").version == "10.20.300"


@pytest.mark.parametrize("version", ["01.0.0", "1.02.0", "1.0.03", "١.0.0"])
def test_selector_rejects_invalid_version_components(version):
    with pytest.raises(RegistryError, match="semantic version"):
        CapabilityRegistry().lookup("inventory.inspect", version)


def test_selector_accepts_zero_and_multidigit_version_components():
    registry = CapabilityRegistry()
    registry.register(definition("0.0.0"))
    registry.register(definition("10.20.300"))
    assert registry.lookup("inventory.inspect", "0.0.0").version == "0.0.0"
    assert registry.lookup("inventory.inspect", "10.20.300").version == "10.20.300"


def test_duplicate_is_stable():
    registry = CapabilityRegistry()
    registry.register(definition())
    with pytest.raises(RegistryError, match="id and version") as error:
        registry.register(definition())
    assert error.value.code == "DUPLICATE_CAPABILITY"


@pytest.mark.parametrize(
    "args", [{}, {"item": 3}, {"item": "x", "path": "/etc/passwd"}]
)
def test_call_is_validation_only_and_rejects_bad_arguments(args):
    registry = CapabilityRegistry()
    registry.register(definition())
    assert not registry.validate_call("inventory.inspect", "1.0.0", args).ok


def test_declared_string_is_inert_data_not_authorization():
    registry = CapabilityRegistry()
    registry.register(definition())
    assert registry.validate_call(
        "inventory.inspect", "1.0.0", {"item": "https://example.com"}
    ).ok


def test_disable_and_unknown_definition_fields():
    registry = CapabilityRegistry()
    registry.register(definition())
    registry.disable("inventory.inspect", "1.0.0")
    assert (
        registry.validate_call("inventory.inspect", "1.0.0", {"item": "x"}).error_code
        == "DISABLED"
    )
    with pytest.raises(RegistryError):
        CapabilityDefinition("bad", "1.0.0", "p", "d", "op", "read", (), (), {}, {})


def test_contract_and_result_are_serializable_without_execution():
    import json

    registry = CapabilityRegistry()
    registry.register(definition())
    assert (
        json.loads(
            json.dumps(registry.lookup("inventory.inspect", "1.0.0").contract())
        )["effect"]
        == "read"
    )
    result = registry.validate_call("inventory.inspect", "1.0.0", {"item": "demo"})
    assert json.loads(result.to_json())["ok"] is True


def test_schema_is_defensively_frozen_and_contract_is_a_copy():
    source = {
        "type": "object",
        "properties": {"item": {"type": "string"}},
        "required": ["item"],
        "additionalProperties": False,
    }
    item = CapabilityDefinition(
        "x",
        "1.0.0",
        "mock",
        "description",
        "op",
        "read",
        ["r"],
        ["p"],
        source,
        definition().contract()["output_schema"],
    )
    source["properties"]["item"]["type"] = "integer"
    registry = CapabilityRegistry()
    registry.register(item)
    exported = registry.lookup("x", "1.0.0").contract()
    exported["input_schema"]["properties"]["item"]["type"] = "integer"
    assert registry.validate_call("x", "1.0.0", {"item": "ok"}).ok
    with pytest.raises(TypeError):
        registry.lookup("x", "1.0.0").input_schema["type"] = "array"


@pytest.mark.parametrize(
    "node",
    [
        {"type": "object", "$ref": "#"},
        {"type": "array", "items": {"type": "string", "$ref": "url"}},
        {
            "type": "array",
            "items": {"type": "string", "enum": ["a"], "unexpected": True},
        },
        {"type": "string", "enum": []},
        {"type": "integer", "enum": [True]},
        {"type": "number", "enum": [float("nan")]},
    ],
)
def test_invalid_recursive_schemas_rejected(node):
    root = {
        "type": "object",
        "properties": {"value": node},
        "required": [],
        "additionalProperties": False,
    }
    with pytest.raises(RegistryError) as error:
        CapabilityDefinition(
            "x",
            "1.0.0",
            "mock",
            "d",
            "op",
            "read",
            ("r",),
            ("p",),
            root,
            definition().contract()["output_schema"],
        )
    assert error.value.code == "INVALID_SCHEMA"


def test_nested_objects_arrays_and_enum_validation():
    schema = {
        "type": "object",
        "properties": {
            "rows": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"n": {"type": "integer", "enum": [1]}},
                    "required": ["n"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["rows"],
        "additionalProperties": False,
    }
    item = CapabilityDefinition(
        "nested",
        "1.0.0",
        "mock",
        "d",
        "op",
        "read",
        ("r",),
        ("p",),
        schema,
        definition().contract()["output_schema"],
    )
    registry = CapabilityRegistry()
    registry.register(item)
    assert registry.validate_call("nested", "1.0.0", {"rows": [{"n": 1}]}).ok
    assert not registry.validate_call("nested", "1.0.0", {"rows": [{"n": 2}]}).ok


@pytest.mark.parametrize("scopes", ["scope", (), ("",), (1,)])
def test_invalid_scopes_are_structured(scopes):
    with pytest.raises(RegistryError):
        CapabilityDefinition(
            "x",
            "1.0.0",
            "mock",
            "d",
            "op",
            "read",
            scopes,
            ("p",),
            definition().contract()["input_schema"],
            definition().contract()["output_schema"],
        )


def test_output_validation_envelope_and_disabled_lookup():
    registry = CapabilityRegistry()
    registry.register(definition())
    valid = registry.validate_output(
        "inventory.inspect", "1.0.0", {"count": 3}, "record:1"
    )
    assert valid.ok and '"count": 3' in valid.to_json()
    assert (
        registry.validate_output(
            "inventory.inspect", "1.0.0", {"count": math.inf}
        ).error_code
        == "INVALID_VALUE"
    )
    assert registry.validate_output("missing", "1.0.0", {}).error_code == "NOT_FOUND"
    registry.disable("inventory.inspect", "1.0.0")
    with pytest.raises(RegistryError, match="disabled"):
        registry.lookup("inventory.inspect", "1.0.0")
    assert (
        registry.validate_output("inventory.inspect", "1.0.0", {"count": 3}).error_code
        == "DISABLED"
    )


@pytest.mark.parametrize("selector", [[], {}, None, 1])
def test_malformed_selectors_return_structured_errors(selector):
    registry = CapabilityRegistry()
    registry.register(definition())
    with pytest.raises(RegistryError) as error:
        registry.lookup(selector, "1.0.0")
    assert error.value.code == "INVALID_IDENTITY"
    with pytest.raises(RegistryError) as error:
        registry.lookup("inventory.inspect", selector)
    assert error.value.code == "INVALID_IDENTITY"
    with pytest.raises(RegistryError) as error:
        registry.disable(selector, "1.0.0")
    assert error.value.code == "INVALID_IDENTITY"
    assert (
        registry.validate_call(selector, "1.0.0", {}).error_code == "INVALID_IDENTITY"
    )
    assert (
        registry.validate_call("inventory.inspect", selector, {}).error_code
        == "INVALID_IDENTITY"
    )
    assert (
        registry.validate_output(selector, "1.0.0", {}).error_code == "INVALID_IDENTITY"
    )
    assert (
        registry.validate_output("inventory.inspect", selector, {}).error_code
        == "INVALID_IDENTITY"
    )


def test_output_result_is_detached_and_deeply_immutable():
    registry = CapabilityRegistry()
    output = {
        "count": 3,
        "nested": [{"items": [1]}],
    }
    # Use an extensible output schema to exercise nested payload snapshots.
    item = CapabilityDefinition(
        "nested",
        "1.0.0",
        "mock",
        "d",
        "op",
        "read",
        ("r",),
        ("p",),
        definition().contract()["input_schema"],
        {
            "type": "object",
            "properties": {
                "count": {"type": "integer"},
                "nested": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "items": {"type": "array", "items": {"type": "integer"}}
                        },
                        "required": ["items"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["count", "nested"],
            "additionalProperties": False,
        },
    )
    registry.register(item)
    result = registry.validate_output("nested", "1.0.0", output)
    assert result.ok
    output["count"] = "changed"
    output["nested"][0]["items"].append(2)
    assert result.to_json() == (
        '{"error_code": null, "ok": true, "provenance_ref": null, '
        '"value": {"count": 3, "nested": [{"items": [1]}]}}'
    )
    with pytest.raises(TypeError):
        result.value["count"] = 4
    with pytest.raises(AttributeError):
        result.value["nested"].append({"items": [2]})


def test_result_freezing_does_not_accept_non_json_python_values():
    from src.capability_registry import CapabilityResult

    for value in ({"items": (1,)}, {"items": {1, 2}}):
        with pytest.raises(RegistryError) as error:
            CapabilityResult(True, value)
        assert error.value.code == "INVALID_VALUE"


@pytest.mark.parametrize("kind", [[], {}, None, 1])
def test_schema_type_must_be_a_string(kind):
    schema = {"type": kind}
    with pytest.raises(RegistryError) as error:
        CapabilityDefinition(
            "x",
            "1.0.0",
            "mock",
            "d",
            "op",
            "read",
            ("r",),
            ("p",),
            schema,
            definition().contract()["output_schema"],
        )
    assert error.value.code == "INVALID_SCHEMA"


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string"},
        {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
            "$dynamicRef": "#",
        },
        {
            "type": "object",
            "properties": {
                "rows": {"type": "array", "items": {"type": "string", "$ref": "#"}}
            },
            "required": [],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {"x": {"type": "string", "enum": [float("inf")]}},
            "required": [],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {"x": {"type": "string", "enum": ["x", "x"]}},
            "required": [],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {},
            "required": [1],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": True,
        },
    ],
)
def test_malformed_schemas_fail_deterministically(schema):
    with pytest.raises(RegistryError) as error:
        CapabilityDefinition(
            "x",
            "1.0.0",
            "mock",
            "d",
            "op",
            "read",
            ("r",),
            ("p",),
            schema,
            definition().contract()["output_schema"],
        )
    assert error.value.code == "INVALID_SCHEMA"


@pytest.mark.parametrize(
    "args",
    [
        {"item": "x", "command": "echo"},
        {"item": "x", "url": "https://example.test"},
        {"item": "x", "path": "/tmp/x"},
        {"item": True},
        {"item": 1},
    ],
)
def test_forbidden_extra_keys_and_boolean_string_or_integer_mismatch(args):
    registry = CapabilityRegistry()
    registry.register(definition())
    assert (
        registry.validate_call("inventory.inspect", "1.0.0", args).error_code
        == "INVALID_INPUT"
    )


@pytest.mark.parametrize(
    "ok,value,error_code,provenance",
    [
        (True, {}, "failure", None),
        (False, {}, None, None),
        (False, {}, "bad", 3),
        (True, float("nan"), None, None),
    ],
)
def test_invalid_result_envelopes_are_rejected(ok, value, error_code, provenance):
    with pytest.raises(RegistryError):
        from src.capability_registry import CapabilityResult

        CapabilityResult(ok, value, error_code, provenance)


def test_registry_declaration_and_validation_never_use_network_or_process(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("offline registry attempted external operation")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    registry = CapabilityRegistry()
    registry.register(definition())
    assert registry.list()
    assert registry.lookup("inventory.inspect", "1.0.0")
    assert registry.validate_call("inventory.inspect", "1.0.0", {"item": "x"}).ok
    assert registry.validate_output(
        "inventory.inspect", "1.0.0", {"count": 1}
    ).to_json()


def test_number_enum_uses_json_numeric_equality_and_rejects_boolean():
    data = definition().contract()
    data["input_schema"] = {
        "type": "object",
        "properties": {"n": {"type": "number", "enum": [1]}},
        "required": ["n"],
        "additionalProperties": False,
    }
    registry = CapabilityRegistry()
    registry.register(CapabilityDefinition.from_mapping(data))
    assert registry.validate_call("inventory.inspect", "1.0.0", {"n": 1}).ok
    assert registry.validate_call("inventory.inspect", "1.0.0", {"n": 1.0}).ok
    assert not registry.validate_call("inventory.inspect", "1.0.0", {"n": True}).ok


def test_number_enum_rejects_duplicate_integer_and_float_representation():
    data = definition().contract()
    data["input_schema"] = {
        "type": "object",
        "properties": {"n": {"type": "number", "enum": [1, 1.0]}},
        "required": ["n"],
        "additionalProperties": False,
    }
    with pytest.raises(RegistryError) as exc:
        CapabilityDefinition.from_mapping(data)
    assert exc.value.code == "INVALID_SCHEMA"


def test_recursive_array_enum_uses_json_numeric_equality():
    data = definition().contract()
    data["input_schema"] = {
        "type": "object",
        "properties": {
            "values": {
                "type": "array",
                "items": {"type": "number"},
                "enum": [[1]],
            }
        },
        "required": ["values"],
        "additionalProperties": False,
    }
    registry = CapabilityRegistry()
    registry.register(CapabilityDefinition.from_mapping(data))
    assert registry.validate_call("inventory.inspect", "1.0.0", {"values": [1.0]}).ok


def test_integer_accepts_integral_float_under_json_schema_semantics():
    data = definition().contract()
    data["input_schema"] = {
        "type": "object",
        "properties": {"n": {"type": "integer", "enum": [1]}},
        "required": ["n"],
        "additionalProperties": False,
    }
    registry = CapabilityRegistry()
    registry.register(CapabilityDefinition.from_mapping(data))
    assert registry.validate_call("inventory.inspect", "1.0.0", {"n": 1}).ok
    assert registry.validate_call("inventory.inspect", "1.0.0", {"n": 1.0}).ok
    for bad in (True, 1.25, float("inf"), float("nan")):
        assert not registry.validate_call("inventory.inspect", "1.0.0", {"n": bad}).ok


def test_integer_enum_integral_float_uniqueness_and_compatibility():
    data = definition().contract()
    data["input_schema"] = {
        "type": "object",
        "properties": {"n": {"type": "integer", "enum": [1.0]}},
        "required": ["n"],
        "additionalProperties": False,
    }
    registry = CapabilityRegistry()
    registry.register(CapabilityDefinition.from_mapping(data))
    assert registry.validate_call("inventory.inspect", "1.0.0", {"n": 1}).ok
    assert registry.validate_call("inventory.inspect", "1.0.0", {"n": 1.0}).ok

    data["input_schema"]["properties"]["n"]["enum"] = [1, 1.0]
    with pytest.raises(RegistryError) as error:
        CapabilityDefinition.from_mapping(data)
    assert error.value.code == "INVALID_SCHEMA"


def test_integer_output_validation_respects_integral_numeric_values():
    registry = CapabilityRegistry()
    registry.register(definition())
    valid = registry.validate_output("inventory.inspect", "1.0.0", {"count": 2.0})
    assert valid.ok
    assert '"count": 2.0' in valid.to_json()
    invalid = registry.validate_output("inventory.inspect", "1.0.0", {"count": 2.5})
    assert not invalid.ok
    assert invalid.error_code == "INVALID_INPUT"


def test_integer_type_rejects_invalid_values_without_enum_filter():
    data = definition().contract()
    data["input_schema"] = {
        "type": "object",
        "properties": {"n": {"type": "integer"}},
        "required": ["n"],
        "additionalProperties": False,
    }
    registry = CapabilityRegistry()
    registry.register(CapabilityDefinition.from_mapping(data))
    for valid in (-2, -0.0, 1.0, 2):
        assert registry.validate_call("inventory.inspect", "1.0.0", {"n": valid}).ok
    for invalid in (False, True, 1.25, float("nan"), float("inf"), -float("inf"), "1"):
        assert not registry.validate_call(
            "inventory.inspect", "1.0.0", {"n": invalid}
        ).ok


@pytest.mark.parametrize("scope_field", ["resource_scope", "permission_scopes"])
@pytest.mark.parametrize("tampered", [None, "local", 42, {"local": "yes"}])
def test_register_rejects_tampered_scope_containers(scope_field, tampered):
    definition_instance = definition()
    object.__setattr__(definition_instance, scope_field, tampered)
    registry = CapabilityRegistry()
    with pytest.raises(RegistryError) as failure:
        registry.register(definition_instance)
    assert failure.value.code == "INVALID_METADATA"
    assert registry.list() == ()


@pytest.mark.parametrize("scope_field", ["resource_scope", "permission_scopes"])
def test_contract_rejects_tampered_scope_containers(scope_field):
    definition_instance = definition()
    object.__setattr__(definition_instance, scope_field, "scope")
    with pytest.raises(RegistryError) as failure:
        definition_instance.contract()
    assert failure.value.code == "INVALID_METADATA"
