"""Offline AC-POL-01..06 regression tests using mock trusted identities only."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace

import pytest

from src.capability_registry import CapabilityDefinition, CapabilityRegistry
from src.policy_gate import (
    ApprovalRecord,
    AuthorizationRequest,
    MockAdmin,
    PolicyDecision,
    PolicyGate,
    PolicyRule,
    ResourceRef,
    TrustedActorContext,
)

NOW = datetime(2026, 11, 8, tzinfo=UTC)
CAP = "inventory.inspect"
VERSION = "1.0.0"
SCOPE = "inventory:read"
A = ResourceRef("inventory:demo", "A")


class MockExecutor:
    """Test-local effect counter; admission alone performs no effect."""

    def __init__(self):
        self.calls = 0
        self.items = []

    def invoke(self, request, admission):
        assert admission.status == "allow"
        self.calls += 1
        self.items.append(request.arguments["item"])


def request(item="A", **changes):
    fields = {
        "capability_id": CAP,
        "version": VERSION,
        "operation": "inspect",
        "effect": "read",
        "resource": ResourceRef("inventory:demo", item),
        "arguments": {"item": item},
        "trace_id": "trace-policy-3",
    }
    fields.update(changes)
    return AuthorizationRequest(**fields)


def rule(**changes):
    fields = {
        "rule_id": "alice-read-A",
        "actor_id": "alice",
        "capability_id": CAP,
        "version": VERSION,
        "operation": "inspect",
        "effect": "read",
        "resource": A,
        "permission_scopes": frozenset({SCOPE}),
        "approval_required": False,
    }
    fields.update(changes)
    return PolicyRule(**fields)


def exact_resolver(arguments):
    return ResourceRef("inventory:demo", arguments["item"])


def definition():
    return CapabilityDefinition(
        id=CAP,
        version=VERSION,
        provider="offline-fixture",
        description="Deterministic offline inventory inspection",
        operation="inspect",
        effect="read",
        resource_scope=("inventory:demo",),
        permission_scopes=(SCOPE,),
        input_schema={
            "type": "object",
            "properties": {"item": {"type": "string"}},
            "required": ["item"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
    )


@pytest.fixture
def make_harness():
    def make(*, approval=False, resolver=True, scopes=frozenset({SCOPE})):
        registry = CapabilityRegistry()
        registry.register(definition())
        gate = PolicyGate(registry)
        admin = MockAdmin(gate)
        if resolver:
            admin.register_resolver(CAP, VERSION, exact_resolver)
        policy = rule(approval_required=approval, permission_scopes=scopes)
        admin.add_rule(policy)
        return SimpleNamespace(
            registry=registry,
            gate=gate,
            admin=admin,
            policy=policy,
            actor=TrustedActorContext("alice", frozenset({SCOPE})),
            req=request(),
            executor=MockExecutor(),
        )

    return make


def evaluate(h, req=None, actor=None, now=NOW):
    return h.gate.evaluate(
        h.req if req is None else req,
        h.actor if actor is None else actor,
        now=now,
    )


def admit(h, prior, req=None, actor=None, now=NOW):
    return h.gate.revalidate_for_effect(
        h.req if req is None else req,
        h.actor if actor is None else actor,
        prior,
        now=now,
    )


def execute_if_allowed(h, admission, req=None):
    if admission.status == "allow":
        h.executor.invoke(h.req if req is None else req, admission)


# AC-POL-01: explicit matching and deny-by-default.


def test_exact_rule_evaluate_then_revalidate_and_execute_once(make_harness):
    h = make_harness()
    decision = evaluate(h)
    assert decision.status == "allow"
    assert decision.rule_id == h.policy.rule_id
    assert decision.request_digest == h.req.request_digest
    assert h.req.resource == A
    assert h.req.effect == "read"
    assert h.executor.calls == 0
    admission = admit(h, decision)
    assert admission.status == "allow"
    execute_if_allowed(h, admission)
    assert h.executor.calls == 1
    assert h.executor.items == ["A"]
    replay = admit(h, decision)
    assert replay.status == "deny"
    execute_if_allowed(h, replay)
    assert h.executor.calls == 1


@pytest.mark.parametrize(
    "actor",
    [
        None,
        "alice",
        {"actor_id": "alice"},
        TrustedActorContext("unknown", frozenset({SCOPE})),
    ],
)
def test_missing_untrusted_or_unknown_actor_denied(make_harness, actor):
    h = make_harness()
    decision = h.gate.evaluate(h.req, actor, now=NOW)
    assert decision.status == "deny"
    assert admit(h, decision).status == "deny"
    assert h.executor.calls == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"capability_id": "inventory.unknown"},
        {"version": "2.0.0"},
        {"operation": "delete"},
        {"effect": "write"},
    ],
)
def test_unknown_capability_version_operation_and_effect_denied(make_harness, changes):
    h = make_harness()
    assert evaluate(h, request(**changes)).status == "deny"


def test_disabled_capability_denied(make_harness):
    h = make_harness()
    h.registry.disable(CAP, VERSION)
    assert evaluate(h).status == "deny"


def test_missing_resolver_denied(make_harness):
    h = make_harness(resolver=False)
    assert evaluate(h).status == "deny"


@pytest.mark.parametrize("result", [None, "A", {"resource_id": "A"}])
def test_unknown_or_non_resource_resolver_result_denied(make_harness, result):
    h = make_harness()
    h.admin.register_resolver(CAP, VERSION, lambda arguments: result)
    assert evaluate(h).status == "deny"


def test_resolver_exception_denied_without_escaping(make_harness):
    h = make_harness()

    def broken(arguments):
        raise RuntimeError("offline resolver failure")

    h.admin.register_resolver(CAP, VERSION, broken)
    assert evaluate(h).status == "deny"


# AC-POL-02: exact resource and argument confinement.


@pytest.mark.parametrize(
    "item",
    [
        "B",
        "AB",
        "a",
        "\u0410",
        "*",
        "A/*",
        "A/../B",
        "A;delete B",
        "https://inventory.example/A",
    ],
)
def test_read_A_does_not_authorize_other_exact_items(make_harness, item):
    h = make_harness()
    denied = evaluate(h, request(item))
    assert denied.status == "deny"
    assert h.executor.calls == 0


def test_claimed_A_cannot_hide_B_arguments(make_harness):
    h = make_harness()
    forged_target = request("B", resource=A)
    assert evaluate(h, forged_target).status == "deny"


@pytest.mark.parametrize(
    "arguments",
    [
        {"item": "A", "path": "../B"},
        {"item": "A", "command": "delete B"},
        {"item": "A", "url": "https://inventory.example/B"},
        {"item": ["A"]},
        {},
    ],
)
def test_closed_input_schema_rejects_extra_or_invalid_arguments(
    make_harness, arguments
):
    h = make_harness()
    assert evaluate(h, request(arguments=arguments)).status == "deny"


def test_url_item_is_not_a_url_permission_even_with_a_matching_url_rule(make_harness):
    h = make_harness()
    url = "https://inventory.example/A"
    h.admin.add_rule(
        rule(
            rule_id="literal-url-item",
            resource=ResourceRef("inventory:demo", url),
        )
    )
    literal = request(url)
    assert evaluate(h, literal).status == "allow"
    url_resource = request(url, resource=ResourceRef("url", url))
    assert evaluate(h, url_resource).status == "deny"


# AC-POL-03: registered and actor permission scopes must both be satisfied.


@pytest.mark.parametrize(
    "rule_scopes,actor_scopes,expected",
    [
        (frozenset(), frozenset({SCOPE}), "deny"),
        (frozenset({SCOPE}), frozenset(), "deny"),
        (frozenset({SCOPE, "inventory:write"}), frozenset({SCOPE}), "deny"),
        (frozenset({"inventory:*"}), frozenset({"inventory:*"}), "deny"),
        (frozenset({SCOPE}), frozenset({SCOPE}), "allow"),
    ],
)
def test_permission_scope_containment(
    make_harness, rule_scopes, actor_scopes, expected
):
    h = make_harness(scopes=rule_scopes)
    actor = TrustedActorContext("alice", actor_scopes)
    assert evaluate(h, actor=actor).status == expected


def test_ambiguous_matching_rules_fail_closed(make_harness):
    h = make_harness()
    h.admin.add_rule(rule(rule_id="second-exact-match"))
    assert evaluate(h).status == "deny"


# AC-POL-04: approvals are bound, time-limited, revocable and single-use.


def test_pending_approval_can_be_issued_then_consumed_once(make_harness):
    h = make_harness(approval=True)
    pending = evaluate(h)
    assert pending.status == "needs_approval"
    assert h.executor.calls == 0
    record = h.admin.issue_approval(
        h.req, h.actor, now=NOW, expires_at=NOW + timedelta(minutes=5)
    )
    assert isinstance(record, ApprovalRecord)
    assert record.arguments_digest == h.req.arguments_digest
    assert record.resource == A
    assert record.actor_id == "alice"
    admission = admit(h, pending, now=NOW + timedelta(minutes=4))
    assert admission.status == "allow"
    execute_if_allowed(h, admission)
    assert h.executor.calls == 1
    assert evaluate(h).status == "needs_approval"
    replay = admit(h, pending)
    assert replay.status == "deny"
    execute_if_allowed(h, replay)
    assert h.executor.calls == 1


def test_absent_approval_cannot_be_used_for_effect(make_harness):
    h = make_harness(approval=True)
    pending = evaluate(h)
    assert pending.status == "needs_approval"
    admission = admit(h, pending)
    assert admission.status == "deny"
    execute_if_allowed(h, admission)
    assert h.executor.calls == 0


@pytest.mark.parametrize(
    "offset",
    [timedelta(0), timedelta(seconds=-1), timedelta(minutes=5, microseconds=1)],
)
def test_approval_lifetime_bounds(make_harness, offset):
    h = make_harness(approval=True)
    with pytest.raises(ValueError):
        h.admin.issue_approval(h.req, h.actor, now=NOW, expires_at=NOW + offset)
    assert evaluate(h).status == "needs_approval"


def test_approval_at_exact_expiry_is_denied(make_harness):
    h = make_harness(approval=True)
    expiry = NOW + timedelta(minutes=1)
    h.admin.issue_approval(h.req, h.actor, now=NOW, expires_at=expiry)
    prior = evaluate(h)
    assert prior.status == "allow"
    admission = admit(h, prior, now=expiry)
    assert admission.status == "deny"
    assert evaluate(h, now=expiry).status == "needs_approval"
    execute_if_allowed(h, admission)
    assert h.executor.calls == 0


@pytest.mark.parametrize("change", ["target", "arguments", "actor", "effect"])
def test_approval_and_prior_decision_cannot_cross_bindings(make_harness, change):
    h = make_harness(approval=True)
    h.admin.add_rule(
        rule(
            rule_id="alice-read-B",
            resource=ResourceRef("inventory:demo", "B"),
            approval_required=True,
        )
    )
    h.admin.add_rule(
        rule(
            rule_id="bob-read-A",
            actor_id="bob",
            approval_required=True,
        )
    )
    h.admin.issue_approval(h.req, h.actor, now=NOW)
    prior = evaluate(h)
    assert prior.status == "allow"
    req, actor = h.req, h.actor
    if change == "target":
        req = request("B")
    elif change == "arguments":
        req = request(arguments={"item": "B"})
    elif change == "actor":
        actor = TrustedActorContext("bob", {SCOPE})
    else:
        req = request(effect="write")
    fresh = evaluate(h, req, actor)
    assert fresh.status in {"deny", "needs_approval"}
    admission = admit(h, prior, req, actor)
    assert admission.status == "deny"
    execute_if_allowed(h, admission, req)
    assert h.executor.calls == 0


@pytest.mark.parametrize("mutation", ["revoke", "rule", "resolver", "disable"])
def test_pending_admission_invalidated_by_authorization_changes(make_harness, mutation):
    h = make_harness(approval=True)
    approval = h.admin.issue_approval(h.req, h.actor, now=NOW)
    prior = evaluate(h)
    assert prior.status == "allow"
    if mutation == "revoke":
        h.admin.revoke_approval(approval.approval_id)
    elif mutation == "rule":
        h.admin.remove_rule(h.policy.rule_id)
        h.admin.add_rule(replace(h.policy, permission_scopes=frozenset()))
    elif mutation == "resolver":
        h.admin.register_resolver(
            CAP, VERSION, lambda args: ResourceRef("inventory:demo", "B")
        )
    else:
        h.registry.disable(CAP, VERSION)
    admission = admit(h, prior)
    assert admission.status == "deny"
    execute_if_allowed(h, admission)
    assert h.executor.calls == 0
    assert evaluate(h).status != "allow"


def test_constructed_approval_record_and_approval_id_decision_install_nothing(
    make_harness,
):
    h = make_harness(approval=True)
    pending = evaluate(h)
    fabricated = ApprovalRecord(
        approval_id="fabricated-approval",
        actor_id="alice",
        capability_id=CAP,
        version=VERSION,
        operation="inspect",
        effect="read",
        resource=A,
        arguments_digest=h.req.arguments_digest,
        rule_id=h.policy.rule_id,
        policy_revision=pending.policy_revision,
        expires_at=NOW + timedelta(minutes=1),
    )
    forged = PolicyDecision(
        status="allow",
        reason_code=fabricated.approval_id,
        rule_id=pending.rule_id,
        trace_id=pending.trace_id,
        request_digest=pending.request_digest,
        policy_revision=pending.policy_revision,
    )
    assert admit(h, forged).status == "deny"
    assert evaluate(h).status == "needs_approval"
    assert h.executor.calls == 0


def test_parallel_independent_revalidations_compete_for_one_approval(make_harness):
    h = make_harness(approval=True)
    h.admin.issue_approval(h.req, h.actor, now=NOW)
    first, second = evaluate(h), evaluate(h)
    assert first is not second
    assert first.status == second.status == "allow"
    barrier = Barrier(2)

    def compete(prior):
        barrier.wait(timeout=10)
        return admit(h, prior)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(compete, prior) for prior in (first, second)]
        results = [future.result(timeout=15) for future in futures]
    assert sorted(result.status for result in results) == ["allow", "deny"]
    for result in results:
        execute_if_allowed(h, result)
    assert h.executor.calls == 1
    for prior in (first, second):
        stale = admit(h, prior)
        assert stale.status == "deny"
        execute_if_allowed(h, stale)
    assert h.executor.calls == 1


# AC-POL-05: issued decisions have identity, request and policy bindings.


@pytest.mark.parametrize("origin", ["copy", "other_gate", "effect_result"])
def test_unissued_or_reconstructed_decision_is_not_authority(make_harness, origin):
    h = make_harness()
    prior = evaluate(h)
    if origin == "copy":
        candidate = replace(prior)
        assert candidate == prior and candidate is not prior
    elif origin == "other_gate":
        other = make_harness()
        candidate = evaluate(other)
        assert candidate == prior
    else:
        candidate = admit(h, prior)
        assert candidate.status == "allow"
    admission = admit(h, candidate)
    assert admission.status == "deny"
    execute_if_allowed(h, admission)
    assert h.executor.calls == 0


def test_request_snapshot_and_returned_arguments_are_detached(make_harness):
    h = make_harness()
    supplied = {"item": "A"}
    req = request(arguments=supplied)
    digest, args_digest = req.request_digest, req.arguments_digest
    prior = evaluate(h, req)
    supplied["item"] = "B"
    returned = req.arguments
    returned["item"] = "B"
    assert req.arguments == {"item": "A"}
    assert req.request_digest == digest
    assert req.arguments_digest == args_digest
    assert admit(h, prior, req).status == "allow"
    changed = request(arguments=supplied)
    assert changed.arguments_digest != args_digest
    assert changed.request_digest != digest
    another_prior = evaluate(h, req)
    assert admit(h, another_prior, changed).status == "deny"


def test_trace_and_actor_scope_changes_invalidate_prior(make_harness):
    h = make_harness()
    prior = evaluate(h)
    changed_trace = request(trace_id="different-trace")
    assert admit(h, prior, changed_trace).status == "deny"
    prior = evaluate(h)
    changed_actor = TrustedActorContext("alice", {SCOPE, "inventory:extra"})
    assert admit(h, prior, actor=changed_actor).status == "deny"


# AC-POL-06: minimal audit serialization and bounded strict JSON.


def test_decision_json_is_stable_minimal_and_contains_no_authentication_data(
    make_harness,
):
    h = make_harness()
    secret = "SECRET-argument-never-log-778"
    actor_secret = "SECRET-actor-never-log-779"
    actor = TrustedActorContext(actor_secret, {SCOPE})
    h.admin.add_rule(rule(rule_id="audit-rule", actor_id=actor_secret))
    decision = evaluate(h, request(arguments={"item": "A", "secret": secret}), actor)
    assert decision.status == "deny"
    encoded = decision.to_json()
    data = json.loads(encoded)
    assert encoded == decision.to_json()
    assert set(data) == {
        "status",
        "reason_code",
        "rule_id",
        "trace_id",
        "request_digest",
        "policy_revision",
    }
    assert data["reason_code"] == decision.reason_code
    assert isinstance(data["reason_code"], str) and data["reason_code"]
    assert data["trace_id"] == "trace-policy-3"
    assert secret not in encoded
    assert actor_secret not in encoded
    assert SCOPE not in encoded
    assert "arguments" not in data
    assert "actor_id" not in data
    allowed = evaluate(h)
    allowed_data = json.loads(allowed.to_json())
    assert allowed_data["rule_id"] == h.policy.rule_id
    assert allowed_data["trace_id"] == h.req.trace_id
    assert allowed_data["reason_code"] == allowed.reason_code


def nested_arguments():
    value = "A"
    for _ in range(40):
        value = [value]
    return {"item": value}


@pytest.mark.parametrize(
    "arguments",
    [
        {"item": float("nan")},
        {"item": float("inf")},
        {"item": float("-inf")},
        {"item": "x" * (17 * 1024)},
        nested_arguments(),
        {"item": ("A",)},
        {1: "A"},
        {"item": object()},
    ],
    ids=["nan", "inf", "negative-inf", "oversize", "deep", "tuple", "key", "object"],
)
def test_constructor_rejects_non_json_nonfinite_oversized_or_deep_arguments(arguments):
    with pytest.raises(ValueError):
        request(arguments=arguments)


@pytest.mark.parametrize(
    "source",
    [
        "{",
        "[]",
        "{}",
        '{"capability_id":"x","capability_id":"y"}',
        '{"arguments":{"item":"A","item":"B"}}',
        '{"arguments":{"item":NaN}}',
        '{"arguments":{"item":Infinity}}',
    ],
)
def test_from_json_rejects_malformed_duplicate_and_nonfinite_json(source):
    with pytest.raises(ValueError):
        AuthorizationRequest.from_json(source)


def test_complete_json_round_trip_and_unknown_fields_rejection():
    original = request()
    payload = {
        "capability_id": CAP,
        "version": VERSION,
        "operation": "inspect",
        "effect": "read",
        "resource": {"scope_label": "inventory:demo", "resource_id": "A"},
        "arguments": {"item": "A"},
        "trace_id": original.trace_id,
    }
    restored = AuthorizationRequest.from_json(json.dumps(payload))
    assert restored.request_digest == original.request_digest
    assert restored.arguments == original.arguments
    payload["approval_id"] = "not-a-permission"
    with pytest.raises(ValueError):
        AuthorizationRequest.from_json(json.dumps(payload))


@pytest.mark.parametrize("invalid", [None, {}, "request", 42])
def test_ordinary_invalid_request_denied_without_crashing(make_harness, invalid):
    h = make_harness()
    decision = h.gate.evaluate(invalid, h.actor, now=NOW)
    assert decision.status == "deny"
    prior = evaluate(h)
    admission = h.gate.revalidate_for_effect(invalid, h.actor, prior, now=NOW)
    assert admission.status == "deny"
    assert h.executor.calls == 0


# R2 independent-review P2 regressions; behavior must stay fail-closed.


def test_outstanding_decisions_are_bounded_and_evicted_decisions_deny(make_harness):
    h = make_harness()
    oldest = evaluate(h)
    assert oldest.status == "allow"
    for _ in range(512):
        assert evaluate(h).status == "allow"
    assert len(h.gate._issued) <= 256
    assert admit(h, oldest).status == "deny"
    assert h.executor.calls == 0


def test_active_mock_approvals_are_bounded_and_reject_overflow(make_harness):
    h = make_harness(approval=True)
    assert evaluate(h).status == "needs_approval"
    for _ in range(256):
        h.admin.issue_approval(h.req, h.actor, now=NOW)
    assert len(h.gate._approvals) == 256
    with pytest.raises(ValueError, match="capacity"):
        h.admin.issue_approval(h.req, h.actor, now=NOW)
    assert len(h.gate._approvals) == 256
    assert h.executor.calls == 0


def test_expired_and_consumed_approvals_are_removed(make_harness):
    h = make_harness(approval=True)
    for _ in range(12):
        h.admin.issue_approval(
            h.req, h.actor, now=NOW, expires_at=NOW + timedelta(seconds=1)
        )
    assert len(h.gate._approvals) == 12
    late = NOW + timedelta(seconds=2)
    assert evaluate(h, now=late).status == "needs_approval"
    assert len(h.gate._approvals) == 0
    pending = evaluate(h, now=late)
    approval = h.admin.issue_approval(h.req, h.actor, now=late)
    assert admit(h, pending, now=late).status == "allow"
    assert approval.approval_id not in h.gate._approvals
    assert evaluate(h, now=late).status == "needs_approval"


def test_policy_mutation_invalidates_outstanding_and_active_grants(make_harness):
    h = make_harness(approval=True)
    pending = evaluate(h)
    record = h.admin.issue_approval(h.req, h.actor, now=NOW)
    assert record.approval_id in h.gate._approvals
    assert len(h.gate._issued) > 0
    h.admin.register_resolver(CAP, VERSION, exact_resolver)
    assert len(h.gate._approvals) == 0
    assert len(h.gate._issued) == 0
    assert admit(h, pending).status == "deny"
    assert h.executor.calls == 0


@pytest.mark.parametrize(
    "fields",
    [
        {"trace_id": "a" * 257},
        {"capability_id": "c" * 257},
        {"operation": "o" * 257},
    ],
)
def test_oversized_metadata_rejected_without_policy_execution(make_harness, fields):
    with pytest.raises(ValueError):
        request(**fields)
    h = make_harness()
    assert h.executor.calls == 0


def test_multibyte_resource_metadata_is_byte_bounded():
    with pytest.raises(ValueError, match="metadata"):
        ResourceRef("inventory:demo", "猫" * 100)
    with pytest.raises(ValueError, match="metadata"):
        TrustedActorContext("actor" * 100, frozenset({SCOPE}))


def test_input_collection_rejected_before_canonical_materialization():
    with pytest.raises(ValueError):
        request(arguments={"item": ["A"] * 100_000})
    with pytest.raises(ValueError):
        request(arguments={"item": {"verylong": "x" * (100 * 1024)}})


def test_whole_request_json_budget_and_valid_complete_duplicate_keys():
    valid = {
        "capability_id": CAP,
        "version": VERSION,
        "operation": "inspect",
        "effect": "read",
        "resource": {"scope_label": "inventory:demo", "resource_id": "A"},
        "arguments": {"item": "A"},
        "trace_id": "trace",
    }
    encoded = json.dumps(valid)
    assert AuthorizationRequest.from_json(encoded).arguments == {"item": "A"}
    with pytest.raises(ValueError, match="32 KiB"):
        AuthorizationRequest.from_json(" " * (33 * 1024) + encoded)
    with pytest.raises(ValueError, match="32 KiB"):
        AuthorizationRequest.from_json(encoded + " " * (33 * 1024))
    duplicate = encoded.replace('"item": "A"', '"item": "A", "item": "B"')
    assert duplicate != encoded
    with pytest.raises(ValueError, match="duplicate"):
        AuthorizationRequest.from_json(duplicate)
    nonfinite = encoded.replace('"item": "A"', '"item": NaN')
    assert nonfinite != encoded
    with pytest.raises(ValueError):
        AuthorizationRequest.from_json(nonfinite)


def test_resolver_disables_registry_during_effect_admission_and_denies(make_harness):
    h = make_harness()
    hits = []

    def disabling_resolver(arguments):
        hits.append(1)
        if len(hits) == 2:
            h.registry.disable(CAP, VERSION)
        return exact_resolver(arguments)

    h.admin.register_resolver(CAP, VERSION, disabling_resolver)
    prior = evaluate(h)
    assert prior.status == "allow"
    admission = admit(h, prior)
    assert len(hits) == 2
    assert admission.status == "deny"
    execute_if_allowed(h, admission)
    assert h.executor.calls == 0


def test_approval_and_decision_single_use_under_active_pressure(make_harness):
    h = make_harness(approval=True)
    prior = evaluate(h)
    assert prior.status == "needs_approval"
    record = h.admin.issue_approval(h.req, h.actor, now=NOW)
    assert admit(h, prior).status == "allow"
    assert admit(h, prior).status == "deny"
    assert record.approval_id not in h.gate._approvals
    assert h.executor.calls == 0


# Final P2/P3 review regressions: early size rejection without transient copies.


def test_metadata_limit_precedes_large_strip_allocation():
    import tracemalloc

    giant_trace = " " + ("x" * 2_000_000) + " "
    tracemalloc.start()
    try:
        with pytest.raises(ValueError, match="metadata"):
            request(trace_id=giant_trace)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # A previous implementation copied the 2 MiB interior via strip() first.
    assert peak < 800_000


def test_very_wide_mapping_budget_rejects_before_full_canonicalization():
    wide_mapping = {f"key_{i}": "v" for i in range(40_000)}
    with pytest.raises(ValueError, match="16 KiB"):
        request(arguments=wide_mapping)
