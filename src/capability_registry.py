"""Offline, declaration-only capability registry with strict local validation."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any


class RegistryError(ValueError):
    """Stable, machine-readable registry validation failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


_TYPES = {"string", "integer", "number", "boolean", "object", "array"}
_PRIMITIVE = _TYPES - {"object", "array"}
_EFFECTS = {"read", "analyze", "propose", "write", "disruptive"}
_VERSION_PATTERN = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"


def _json_value(value: Any, depth: int = 0) -> None:
    if depth > 64:
        raise RegistryError("INVALID_VALUE", "JSON value exceeds maximum nesting")
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise RegistryError(
                "INVALID_VALUE", "non-finite numbers are not JSON values"
            )
        return
    if isinstance(value, list):
        for item in value:
            _json_value(item, depth + 1)
        return
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        for item in value.values():
            _json_value(item, depth + 1)
        return
    raise RegistryError("INVALID_VALUE", "value is not JSON-safe")


def _schema(value: Any, where: str, depth: int = 0) -> None:
    if depth > 32 or not isinstance(value, dict):
        raise RegistryError("INVALID_SCHEMA", f"invalid {where} schema")
    kind = value.get("type")
    if not isinstance(kind, str) or kind not in _TYPES:
        raise RegistryError("INVALID_SCHEMA", f"unsupported {where} schema type")
    if depth == 0 and kind != "object":
        raise RegistryError("INVALID_SCHEMA", f"{where} root schema must be an object")
    if kind == "object":
        allowed = {
            "type",
            "properties",
            "required",
            "additionalProperties",
            "description",
            "enum",
        }
    elif kind == "array":
        allowed = {"type", "items", "description", "enum"}
    else:
        allowed = {"type", "description", "enum"}
    if set(value) - allowed:
        raise RegistryError("INVALID_SCHEMA", f"unknown {where} schema keyword")
    if "description" in value and not isinstance(value["description"], str):
        raise RegistryError("INVALID_SCHEMA", f"invalid {where} description")
    if "enum" in value:
        values = value["enum"]
        if not isinstance(values, list) or not values:
            raise RegistryError(
                "INVALID_SCHEMA", f"{where} enum must be a nonempty list"
            )
        for member in values:
            try:
                _json_value(member)
            except RegistryError as exc:
                raise RegistryError(
                    "INVALID_SCHEMA", f"{where} enum contains a non-JSON value"
                ) from exc
            if not _matches_type(kind, member):
                raise RegistryError(
                    "INVALID_SCHEMA", f"{where} enum member has wrong type"
                )
        if any(_same_json(a, b) for i, a in enumerate(values) for b in values[i + 1 :]):
            raise RegistryError(
                "INVALID_SCHEMA", f"{where} enum members must be unique"
            )
    if kind == "object":
        props, required = value.get("properties"), value.get("required")
        if not isinstance(props, dict) or not all(isinstance(k, str) for k in props):
            raise RegistryError(
                "INVALID_SCHEMA", f"{where} properties must be an object"
            )
        if not isinstance(required, list) or not all(
            isinstance(k, str) for k in required
        ):
            raise RegistryError(
                "INVALID_SCHEMA", f"{where} required must be a string list"
            )
        if len(set(required)) != len(required) or set(required) - set(props):
            raise RegistryError(
                "INVALID_SCHEMA", f"{where} required fields must be declared and unique"
            )
        if value.get("additionalProperties") is not False:
            raise RegistryError(
                "INVALID_SCHEMA", f"{where} must deny additional properties explicitly"
            )
        for name, spec in props.items():
            _schema(spec, f"{where}.{name}", depth + 1)
    elif kind == "array":
        if "items" not in value:
            raise RegistryError("INVALID_SCHEMA", f"{where} array requires items")
        _schema(value["items"], f"{where}[]", depth + 1)


def _same_json(left: Any, right: Any) -> bool:
    if type(left) is not type(right):
        # JSON numbers do not distinguish integer and floating-point encodings.
        # Exact built-in types also prevent bool from comparing equal to 0 or 1.
        if type(left) in (int, float) and type(right) in (int, float):
            return left == right
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _same_json(a, b) for a, b in zip(left, right)
        )
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _same_json(left[k], right[k]) for k in left
        )
    return left == right


def _matches_type(kind: str, value: Any) -> bool:
    return {
        "string": lambda: isinstance(value, str),
        "integer": lambda: (
            (isinstance(value, int) and not isinstance(value, bool))
            or (
                isinstance(value, float) and math.isfinite(value) and value.is_integer()
            )
        ),
        "number": lambda: (
            isinstance(value, (int, float)) and not isinstance(value, bool)
        ),
        "boolean": lambda: isinstance(value, bool),
        "object": lambda: isinstance(value, dict),
        "array": lambda: isinstance(value, list),
    }[kind]()


def _checked_scopes(label: str, scopes: Any) -> tuple[str, ...]:
    if (
        not isinstance(scopes, (tuple, list))
        or not scopes
        or not all(isinstance(item, str) and item.strip() for item in scopes)
    ):
        raise RegistryError(
            "INVALID_METADATA", f"{label} scopes must be a nonempty string sequence"
        )
    return tuple(scopes)


def _freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, MappingProxyType):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def _validate_selector(capability_id: Any, version: Any) -> tuple[str, str]:
    if not isinstance(capability_id, str) or not re.fullmatch(
        r"[a-z][a-z0-9_.-]*", capability_id
    ):
        raise RegistryError("INVALID_IDENTITY", "invalid capability id")
    if not isinstance(version, str) or not re.fullmatch(_VERSION_PATTERN, version):
        raise RegistryError("INVALID_IDENTITY", "invalid semantic version")
    return capability_id, version


def _validate(data: Any, schema: dict[str, Any], where: str = "value") -> None:
    _json_value(data)
    kind = schema["type"]
    if not _matches_type(kind, data):
        raise RegistryError("INVALID_INPUT", f"{where} has invalid type")
    if "enum" in schema and not any(
        _same_json(data, member) for member in schema["enum"]
    ):
        raise RegistryError("INVALID_INPUT", f"{where} is not an allowed enum member")
    if kind == "object":
        props = schema["properties"]
        if set(data) - set(props) or set(schema["required"]) - set(data):
            raise RegistryError(
                "INVALID_INPUT", f"{where} has missing or undeclared fields"
            )
        for key, item in data.items():
            _validate(item, props[key], f"{where}.{key}")
    if kind == "array":
        for index, item in enumerate(data):
            _validate(item, schema["items"], f"{where}[{index}]")


@dataclass(frozen=True)
class CapabilityDefinition:
    id: str
    version: str
    provider: str
    description: str
    operation: str
    effect: str
    resource_scope: tuple[str, ...]
    permission_scopes: tuple[str, ...]
    input_schema: Any
    output_schema: Any

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not re.fullmatch(
            r"[a-z][a-z0-9_.-]*", self.id
        ):
            raise RegistryError("INVALID_IDENTITY", "invalid capability id")
        if not isinstance(self.version, str) or not re.fullmatch(
            _VERSION_PATTERN, self.version
        ):
            raise RegistryError("INVALID_IDENTITY", "invalid semantic version")
        if not all(
            isinstance(item, str) and item.strip()
            for item in (self.provider, self.description, self.operation)
        ):
            raise RegistryError(
                "INVALID_METADATA",
                "provider, description and operation are required strings",
            )
        if not isinstance(self.effect, str) or self.effect not in _EFFECTS:
            raise RegistryError("INVALID_METADATA", "unknown effect")
        for label, scopes in (
            ("resource", self.resource_scope),
            ("permission", self.permission_scopes),
        ):
            object.__setattr__(
                self,
                "resource_scope" if label == "resource" else "permission_scopes",
                _checked_scopes(label, scopes),
            )
        for name in ("input_schema", "output_schema"):
            schema = getattr(self, name)
            _schema(schema, name)
            object.__setattr__(self, name, _freeze(schema))

    @classmethod
    def from_mapping(cls, mapping: dict[str, Any]) -> CapabilityDefinition:
        fields = {
            "id",
            "version",
            "provider",
            "description",
            "operation",
            "effect",
            "resource_scope",
            "permission_scopes",
            "input_schema",
            "output_schema",
        }
        if not isinstance(mapping, dict) or set(mapping) != fields:
            raise RegistryError(
                "INVALID_METADATA", "definition fields do not match required metadata"
            )
        try:
            return cls(**mapping)
        except TypeError as exc:
            raise RegistryError(
                "INVALID_METADATA", "invalid definition metadata"
            ) from exc

    def contract(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "version": self.version,
            "provider": self.provider,
            "description": self.description,
            "operation": self.operation,
            "effect": self.effect,
            "resource_scope": list(_checked_scopes("resource", self.resource_scope)),
            "permission_scopes": list(
                _checked_scopes("permission", self.permission_scopes)
            ),
            "input_schema": _thaw(self.input_schema),
            "output_schema": _thaw(self.output_schema),
        }


@dataclass(frozen=True)
class CapabilityResult:
    ok: bool
    value: Any = None
    error_code: str | None = None
    provenance_ref: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.ok, bool) or (
            self.provenance_ref is not None and not isinstance(self.provenance_ref, str)
        ):
            raise RegistryError("INVALID_RESULT", "invalid result envelope")
        if (
            self.ok
            and self.error_code is not None
            or not self.ok
            and (not isinstance(self.error_code, str) or not self.error_code)
        ):
            raise RegistryError(
                "INVALID_RESULT", "success/error envelope invariant violated"
            )
        _json_value(self.value)
        object.__setattr__(self, "value", _freeze(self.value))

    def to_json(self) -> str:
        try:
            return json.dumps(
                {
                    "ok": self.ok,
                    "value": _thaw(self.value),
                    "error_code": self.error_code,
                    "provenance_ref": self.provenance_ref,
                },
                sort_keys=True,
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise RegistryError("INVALID_RESULT", "result is not JSON-safe") from exc


class CapabilityRegistry:
    def __init__(self) -> None:
        self._definitions: dict[tuple[str, str], CapabilityDefinition] = {}
        self._disabled: set[tuple[str, str]] = set()

    def register(self, definition: CapabilityDefinition) -> None:
        if not isinstance(definition, CapabilityDefinition):
            raise RegistryError("INVALID_METADATA", "expected a capability definition")
        # Revalidate to fail closed against objects altered outside normal construction.
        definition = CapabilityDefinition.from_mapping(definition.contract())
        key = (definition.id, definition.version)
        if key in self._definitions:
            raise RegistryError(
                "DUPLICATE_CAPABILITY", "id and version already registered"
            )
        self._definitions[key] = definition

    def list(self) -> tuple[CapabilityDefinition, ...]:
        return tuple(self._definitions[key] for key in sorted(self._definitions))

    def lookup(self, capability_id: str, version: str) -> CapabilityDefinition:
        key = _validate_selector(capability_id, version)
        if key in self._disabled:
            raise RegistryError("DISABLED", "capability is disabled")
        try:
            return self._definitions[key]
        except KeyError as exc:
            raise RegistryError("NOT_FOUND", "capability is not registered") from exc

    def disable(self, capability_id: str, version: str) -> None:
        key = _validate_selector(capability_id, version)
        if key not in self._definitions:
            raise RegistryError("NOT_FOUND", "capability is not registered")
        self._disabled.add(key)

    def validate_call(
        self, capability_id: str, version: str, arguments: dict[str, Any]
    ) -> CapabilityResult:
        try:
            definition = self.lookup(capability_id, version)
            _validate(arguments, _thaw(definition.input_schema))
            return CapabilityResult(True, {"validated": True})
        except RegistryError as exc:
            return CapabilityResult(False, error_code=exc.code)

    def validate_output(
        self,
        capability_id: str,
        version: str,
        value: Any,
        provenance_ref: str | None = None,
    ) -> CapabilityResult:
        try:
            definition = self.lookup(capability_id, version)
            if provenance_ref is not None and not isinstance(provenance_ref, str):
                raise RegistryError(
                    "INVALID_INPUT", "provenance reference must be a string"
                )
            _validate(value, _thaw(definition.output_schema), "output")
            return CapabilityResult(True, value, provenance_ref=provenance_ref)
        except RegistryError as exc:
            return CapabilityResult(False, error_code=exc.code)
