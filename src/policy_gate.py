"""Offline mock policy gate; constructors do not authenticate anyone.

MockAdmin and trusted contexts belong to a trusted, in-process test harness.
Decisions and approval IDs are not bearer permissions. Effects happen outside
this gate: admission is not transactional with an effect, and consuming an
approval does not guarantee exactly-once execution or authorize automatic retry.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from threading import RLock
from typing import Any, Literal, cast

from .capability_registry import CapabilityRegistry, RegistryError

Status = Literal["allow", "deny", "needs_approval"]
TrustedResourceResolver = Callable[[dict[str, Any]], "ResourceRef"]
_MAX_BYTES = 16 * 1024
_MAX_JSON_TEXT_BYTES = 32 * 1024
_MAX_METADATA_BYTES = 256
_MAX_OUTSTANDING_DECISIONS = 256
_MAX_ACTIVE_APPROVALS = 256
_MAX_LIFETIME = timedelta(minutes=5)


def _text(value: Any) -> None:
    if type(value) is not str:
        raise ValueError("expected a nonblank string")
    # O(1) character bound precedes strip(), which could allocate a huge copy.
    if len(value) > _MAX_METADATA_BYTES:
        raise ValueError("metadata exceeds 256 bytes")
    if len(value.encode("utf-8")) > _MAX_METADATA_BYTES:
        raise ValueError("metadata exceeds 256 bytes")
    if not value.strip():
        raise ValueError("expected a nonblank string")


def _scopes(value: Any) -> frozenset[str]:
    if not isinstance(value, (tuple, list, set, frozenset)):
        raise TypeError("expected a collection of scopes")
    for item in value:
        _text(item)
    return frozenset(value)


def _time(value: Any) -> None:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("expected a timezone-aware datetime")


def _json_value(value: Any, depth: int = 0, budget: list[int] | None = None) -> None:
    """Validate JSON values with an early streaming size/depth budget.

    The budget conservatively counts minimum serialized bytes before the full
    canonical encoding is allocated. The exact canonical byte count is checked
    afterwards; escaped characters cannot bypass that final check.
    """
    if budget is None:
        budget = [_MAX_BYTES]

    def consume(size: int) -> None:
        budget[0] -= size
        if budget[0] < 0:
            raise ValueError("arguments exceed 16 KiB")

    if depth > 32:
        raise ValueError("arguments exceed maximum nesting")
    if value is None:
        consume(4)
    elif type(value) is bool:
        consume(4 if value else 5)
    elif type(value) is str:
        if len(value) > _MAX_BYTES:
            raise ValueError("string exceeds argument limit")
        consume(len(value) + 2)
    elif type(value) is int:
        # Avoid materializing a huge decimal integer before the bound.
        if value.bit_length() > 12_000:
            raise ValueError("integer exceeds argument limit")
        consume(len(str(value)))
    elif type(value) is float and math.isfinite(value):
        consume(len(str(value)))
    elif type(value) is list:
        consume(2)
        for index, item in enumerate(value):
            if index:
                consume(1)
            _json_value(item, depth + 1, budget)
    elif type(value) is dict:
        consume(2)
        for index, (key, item) in enumerate(value.items()):
            # No prepass across every key before the remaining-byte budget.
            if type(key) is not str:
                raise ValueError("arguments need JSON string keys")
            if len(key) > _MAX_BYTES:
                raise ValueError("object key exceeds argument limit")
            consume(len(key) + 3 + int(index > 0))
            _json_value(item, depth + 1, budget)
    else:
        raise ValueError("arguments must contain finite JSON values")


def _canonical(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _bad_constant(value: str) -> Any:
    raise ValueError("non-finite JSON constant")


@dataclass(frozen=True, slots=True)
class ResourceRef:
    scope_label: str
    resource_id: str

    def __post_init__(self) -> None:
        _text(self.scope_label)
        _text(self.resource_id)


@dataclass(frozen=True, slots=True)
class TrustedActorContext:
    """Mock-only identity assertion supplied by the trusted harness."""

    actor_id: str
    permission_scopes: frozenset[str]

    def __post_init__(self) -> None:
        _text(self.actor_id)
        object.__setattr__(self, "permission_scopes", _scopes(self.permission_scopes))


@dataclass(frozen=True, slots=True, init=False)
class AuthorizationRequest:
    capability_id: str
    version: str
    operation: str
    effect: str
    resource: ResourceRef
    trace_id: str
    _arguments_json: str = field(repr=False)

    def __init__(
        self,
        capability_id: str,
        version: str,
        operation: str,
        effect: str,
        resource: ResourceRef,
        arguments: dict[str, Any],
        trace_id: str,
    ) -> None:
        for value in (capability_id, version, operation, effect, trace_id):
            _text(value)
        if type(resource) is not ResourceRef or type(arguments) is not dict:
            raise ValueError("expected an exact ResourceRef and arguments object")
        _json_value(arguments)
        snapshot = _canonical(arguments)
        if len(snapshot.encode("utf-8")) > _MAX_BYTES:
            raise ValueError("arguments exceed 16 KiB")
        fields: tuple[tuple[str, Any], ...] = (
            ("capability_id", capability_id),
            ("version", version),
            ("operation", operation),
            ("effect", effect),
            ("resource", resource),
            ("trace_id", trace_id),
            ("_arguments_json", snapshot),
        )
        for name, value in fields:
            object.__setattr__(self, name, value)

    @property
    def arguments(self) -> dict[str, Any]:
        return cast(dict[str, Any], json.loads(self._arguments_json))

    @property
    def arguments_digest(self) -> str:
        return _digest(self._arguments_json)

    @property
    def request_digest(self) -> str:
        return _digest(
            _canonical(
                [
                    self.capability_id,
                    self.version,
                    self.operation,
                    self.effect,
                    self.resource.scope_label,
                    self.resource.resource_id,
                    self.arguments_digest,
                    self.trace_id,
                ]
            )
        )

    @classmethod
    def from_json(cls, source: str) -> AuthorizationRequest:
        """Parse a complete request, rejecting duplicate keys at every level."""
        if type(source) is not str:
            raise ValueError("expected JSON text")
        # Prevent parser allocation on untrusted oversized JSON and whitespace.
        if (
            len(source) > _MAX_JSON_TEXT_BYTES
            or len(source.encode("utf-8")) > _MAX_JSON_TEXT_BYTES
        ):
            raise ValueError("request JSON exceeds 32 KiB")
        try:
            data = json.loads(
                source,
                object_pairs_hook=_pairs,
                parse_constant=_bad_constant,
            )
            fields = {
                "capability_id",
                "version",
                "operation",
                "effect",
                "resource",
                "arguments",
                "trace_id",
            }
            if type(data) is not dict or set(data) != fields:
                raise ValueError("invalid request fields")
            resource = data["resource"]
            if type(resource) is not dict or set(resource) != {
                "scope_label",
                "resource_id",
            }:
                raise ValueError("invalid resource fields")
            data["resource"] = ResourceRef(**resource)
            return cls(**data)
        except (TypeError, RecursionError) as exc:
            raise ValueError("invalid request JSON") from exc


@dataclass(frozen=True, slots=True)
class PolicyRule:
    rule_id: str
    actor_id: str
    capability_id: str
    version: str
    operation: str
    effect: str
    resource: ResourceRef
    permission_scopes: frozenset[str]
    approval_required: bool = False

    def __post_init__(self) -> None:
        for value in (
            self.rule_id,
            self.actor_id,
            self.capability_id,
            self.version,
            self.operation,
            self.effect,
        ):
            _text(value)
        if type(self.resource) is not ResourceRef:
            raise ValueError("expected an exact ResourceRef")
        if type(self.approval_required) is not bool:
            raise ValueError("approval_required must be boolean")
        object.__setattr__(self, "permission_scopes", _scopes(self.permission_scopes))


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    status: Status
    reason_code: str
    rule_id: str | None
    trace_id: str
    request_digest: str
    policy_revision: int

    def to_json(self) -> str:
        """Audit fields only; no arguments, actor credentials or approval IDs."""
        return _canonical(asdict(self))


@dataclass(frozen=True, slots=True)
class ApprovalRecord:
    """An informational record; constructing one installs no approval."""

    approval_id: str
    actor_id: str
    capability_id: str
    version: str
    operation: str
    effect: str
    resource: ResourceRef
    arguments_digest: str
    rule_id: str
    policy_revision: int
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class _Check:
    status: Status
    reason: str
    rule: PolicyRule | None = None
    approval: ApprovalRecord | None = None
    contract_digest: str = ""


@dataclass(frozen=True, slots=True)
class _Issued:
    decision: PolicyDecision
    request_digest: str
    actor: TrustedActorContext
    contract_digest: str


class PolicyGate:
    def __init__(self, registry: CapabilityRegistry) -> None:
        self._registry = registry
        self._lock = RLock()
        self._revision = 0
        self._rules: dict[str, PolicyRule] = {}
        self._resolvers: dict[tuple[str, str], TrustedResourceResolver] = {}
        self._approvals: dict[str, ApprovalRecord] = {}
        self._issued: OrderedDict[int, _Issued] = OrderedDict()
        self._next_approval = 0

    def _bump_revision(self) -> None:
        """Invalidate old decisions and approvals after trusted policy changes."""
        self._revision += 1
        self._issued.clear()
        self._approvals.clear()

    def _prune_expired(self, now: datetime) -> None:
        """Retain no expired approval history; the caller holds our local lock."""
        for approval_id, record in tuple(self._approvals.items()):
            if now >= record.expires_at:
                self._approvals.pop(approval_id, None)

    def _check(
        self,
        request: AuthorizationRequest,
        actor: TrustedActorContext,
        now: datetime,
    ) -> _Check:
        if type(request) is not AuthorizationRequest:
            return _Check("deny", "INVALID_REQUEST")
        if type(actor) is not TrustedActorContext:
            return _Check("deny", "INVALID_ACTOR")
        _time(now)
        self._prune_expired(now)
        if not any(rule.actor_id == actor.actor_id for rule in self._rules.values()):
            return _Check("deny", "UNKNOWN_ACTOR")
        definition = self._registry.lookup(request.capability_id, request.version)
        validated = self._registry.validate_call(
            request.capability_id,
            request.version,
            request.arguments,
        )
        if not validated.ok:
            return _Check("deny", "INVALID_ARGUMENTS")
        if (request.operation, request.effect) != (
            definition.operation,
            definition.effect,
        ):
            return _Check("deny", "OPERATION_EFFECT_MISMATCH")
        if request.resource.scope_label not in definition.resource_scope:
            return _Check("deny", "UNDECLARED_RESOURCE_SCOPE")
        resolver = self._resolvers.get((request.capability_id, request.version))
        if resolver is None:
            return _Check("deny", "MISSING_RESOLVER")
        try:
            actual = resolver(request.arguments)
        except Exception:  # noqa: BLE001 - untrusted resolver must fail closed
            return _Check("deny", "RESOLUTION_FAILED")
        # The resolver can mutate the separately owned Registry, including
        # disabling the selected capability. Recheck *after* the callback.
        refreshed = self._registry.lookup(request.capability_id, request.version)
        if (
            not self._registry.validate_call(
                request.capability_id, request.version, request.arguments
            ).ok
            or refreshed.contract() != definition.contract()
        ):
            return _Check("deny", "REGISTRY_CHANGED")
        if type(actual) is not ResourceRef:
            return _Check("deny", "UNKNOWN_RESOURCE")
        if actual != request.resource:
            return _Check("deny", "RESOURCE_MISMATCH")
        matches = [
            rule
            for rule in self._rules.values()
            if (
                rule.actor_id,
                rule.capability_id,
                rule.version,
                rule.operation,
                rule.effect,
                rule.resource,
            )
            == (
                actor.actor_id,
                request.capability_id,
                request.version,
                request.operation,
                request.effect,
                actual,
            )
        ]
        if not matches:
            return _Check("deny", "NO_MATCHING_RULE")
        if len(matches) != 1:
            return _Check("deny", "AMBIGUOUS_RULE")
        rule = matches[0]
        required = frozenset(definition.permission_scopes)
        if not (
            required <= rule.permission_scopes
            and rule.permission_scopes <= actor.permission_scopes
        ):
            return _Check("deny", "INSUFFICIENT_SCOPES", rule)
        contract = _digest(_canonical(definition.contract()))
        if not rule.approval_required:
            return _Check("allow", "AUTHORIZED", rule, contract_digest=contract)
        binding = self._binding(request, actor, rule)
        for approval_id in sorted(self._approvals):
            approval = self._approvals[approval_id]
            if (
                now < approval.expires_at
                and self._approval_binding(approval) == binding
            ):
                return _Check("allow", "APPROVAL_AVAILABLE", rule, approval, contract)
        return _Check(
            "needs_approval",
            "APPROVAL_REQUIRED",
            rule,
            contract_digest=contract,
        )

    def _binding(
        self,
        request: AuthorizationRequest,
        actor: TrustedActorContext,
        rule: PolicyRule,
    ) -> tuple[Any, ...]:
        return (
            actor.actor_id,
            request.capability_id,
            request.version,
            request.operation,
            request.effect,
            request.resource,
            request.arguments_digest,
            rule.rule_id,
            self._revision,
        )

    @staticmethod
    def _approval_binding(approval: ApprovalRecord) -> tuple[Any, ...]:
        return (
            approval.actor_id,
            approval.capability_id,
            approval.version,
            approval.operation,
            approval.effect,
            approval.resource,
            approval.arguments_digest,
            approval.rule_id,
            approval.policy_revision,
        )

    def _safe_check(
        self,
        request: AuthorizationRequest,
        actor: TrustedActorContext,
        now: datetime,
    ) -> _Check:
        revision = self._revision
        try:
            result = self._check(request, actor, now)
        except RegistryError:
            result = _Check("deny", "REGISTRY_REJECTED")
        except (ValueError, TypeError, OverflowError, RecursionError):
            result = _Check("deny", "INVALID_INPUT")
        if revision != self._revision:
            return _Check("deny", "POLICY_CHANGED")
        return result

    def _decision(
        self,
        request: AuthorizationRequest,
        check: _Check,
    ) -> PolicyDecision:
        valid = type(request) is AuthorizationRequest
        return PolicyDecision(
            check.status,
            check.reason,
            check.rule.rule_id if check.rule else None,
            request.trace_id if valid else "",
            request.request_digest if valid else "",
            self._revision,
        )

    def evaluate(
        self,
        request: AuthorizationRequest,
        trusted_actor: TrustedActorContext,
        *,
        now: datetime,
    ) -> PolicyDecision:
        """Inspect current policy without consuming any approval."""
        with self._lock:
            check = self._safe_check(request, trusted_actor, now)
            decision = self._decision(request, check)
            if decision.status != "deny":
                # Expired outstanding decisions are safely evicted oldest-first.
                if len(self._issued) >= _MAX_OUTSTANDING_DECISIONS:
                    self._issued.popitem(last=False)
                self._issued[id(decision)] = _Issued(
                    decision,
                    request.request_digest,
                    trusted_actor,
                    check.contract_digest,
                )
            return decision

    def revalidate_for_effect(
        self,
        request: AuthorizationRequest,
        trusted_actor: TrustedActorContext,
        prior_decision: PolicyDecision,
        *,
        now: datetime,
    ) -> PolicyDecision:
        """One-shot local admission; the harness alone performs any effect."""
        with self._lock:
            issued = self._issued.pop(id(prior_decision), None)
            reason = "INVALID_PRIOR_DECISION"
            if issued is not None and issued.decision is prior_decision:
                if (
                    type(request) is not AuthorizationRequest
                    or type(trusted_actor) is not TrustedActorContext
                    or request.request_digest != issued.request_digest
                    or trusted_actor != issued.actor
                ):
                    reason = "REQUEST_ACTOR_CHANGED"
                elif prior_decision.policy_revision != self._revision:
                    reason = "POLICY_CHANGED"
                else:
                    check = self._safe_check(request, trusted_actor, now)
                    if check.status == "deny":
                        return self._decision(request, check)
                    if (
                        check.rule is None
                        or check.rule.rule_id != prior_decision.rule_id
                        or check.contract_digest != issued.contract_digest
                    ):
                        reason = "AUTHORIZATION_CHANGED"
                    elif check.status != "allow":
                        reason = "APPROVAL_UNAVAILABLE"
                    else:
                        if check.approval is not None:
                            # Delete consumed grants instead of retaining a
                            # second unbounded set of used approval IDs.
                            self._approvals.pop(check.approval.approval_id, None)
                        return self._decision(
                            request,
                            _Check("allow", "EFFECT_AUTHORIZED", check.rule),
                        )
            return self._decision(request, _Check("deny", reason))


class MockAdmin:
    """Trusted test-harness adapter, not an authentication/security boundary.

    Rule/resolver changes and revocation advance the policy revision.
    Issuance does not: a pending decision can receive its exact approval.
    """

    def __init__(self, gate: PolicyGate) -> None:
        self._gate = gate

    def register_resolver(
        self,
        capability_id: str,
        version: str,
        resolver: TrustedResourceResolver,
    ) -> None:
        _text(capability_id)
        _text(version)
        if not callable(resolver):
            raise TypeError("resolver must be callable")
        gate = self._gate
        with gate._lock:
            gate._registry.lookup(capability_id, version)
            gate._resolvers[(capability_id, version)] = resolver
            gate._bump_revision()

    def add_rule(self, rule: PolicyRule) -> None:
        if type(rule) is not PolicyRule:
            raise ValueError("expected an exact PolicyRule")
        gate = self._gate
        with gate._lock:
            if rule.rule_id in gate._rules:
                raise ValueError("duplicate rule ID")
            gate._rules[rule.rule_id] = rule
            gate._bump_revision()

    def remove_rule(self, rule_id: str) -> None:
        _text(rule_id)
        gate = self._gate
        with gate._lock:
            if rule_id in gate._rules:
                del gate._rules[rule_id]
                gate._bump_revision()

    def issue_approval(
        self,
        request: AuthorizationRequest,
        trusted_actor: TrustedActorContext,
        *,
        now: datetime,
        expires_at: datetime | None = None,
    ) -> ApprovalRecord:
        _time(now)
        expiry = expires_at if expires_at is not None else now + timedelta(minutes=1)
        _time(expiry)
        if not now < expiry <= now + _MAX_LIFETIME:
            raise ValueError(
                "approval lifetime must be positive and at most five minutes"
            )
        gate = self._gate
        with gate._lock:
            check = gate._safe_check(request, trusted_actor, now)
            if (
                check.status == "deny"
                or check.rule is None
                or not check.rule.approval_required
            ):
                raise ValueError("no eligible approval-required rule")
            if len(gate._approvals) >= _MAX_ACTIVE_APPROVALS:
                raise ValueError("mock approval capacity reached")
            gate._next_approval += 1
            record = ApprovalRecord(
                str(gate._next_approval),
                trusted_actor.actor_id,
                request.capability_id,
                request.version,
                request.operation,
                request.effect,
                request.resource,
                request.arguments_digest,
                check.rule.rule_id,
                gate._revision,
                expiry,
            )
            gate._approvals[record.approval_id] = record
            return record

    def revoke_approval(self, approval_id: str) -> None:
        _text(approval_id)
        gate = self._gate
        with gate._lock:
            if approval_id in gate._approvals:
                del gate._approvals[approval_id]
                gate._bump_revision()
