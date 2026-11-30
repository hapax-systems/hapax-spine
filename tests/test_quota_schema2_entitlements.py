"""Council schema-2 entitlement evidence stays typed and non-admitting."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from hapax.spine.quota_spend_ledger import QuotaSnapshot, QuotaSpendLedger


def snapshot(**changes):
    value = {
        "snapshot_id": "quota-schema2-test",
        "captured_at": "2026-11-30T02:39:40Z",
        "fresh_until": "2026-11-30T02:44:40Z",
        "route_id": "codex.headless.full",
        "provider": "codex",
        "capacity_pool": "subscription_quota",
        "subscription_quota_state": "fresh",
        "evidence_refs": ["fixture:quota-schema2"],
        "operator_visible_reason": "Synthetic compatibility observation",
    }
    value.update(changes)
    return value


def entitlement(**changes):
    value = snapshot(
        route_id=None,
        admission_compatible=False,
        quota_snapshot_schema=2,
        pool_binding_ref="entitlement:" + "a" * 64,
        pool_policy_digest="b" * 64,
        cohort="weekly.included",
        credit_expires_at="2026-12-05T04:38:42Z",
        payg_fallback_allowed=False,
    )
    value.update(changes)
    return value


def ledger(row, schema):
    return {
        "schema_version": schema,
        "ledger_id": "synthetic-schema2-compatibility",
        "captured_at": row["captured_at"],
        "authority_source": "isap:quota-spend-ledger-20260509",
        "generated_from": ["fixture:quota-schema2"],
        "consumer_permission_after": "private_capacity_routing_tests_only",
        "evidence_refs": ["fixture:quota-schema2"],
        "quota_snapshots": [row],
    }


@pytest.mark.parametrize("schema", [1, 2])
@pytest.mark.parametrize("bound", [False, True])
def test_writer_extensions_survive_ledger_roundtrip(schema, bound):
    row = (
        entitlement()
        if bound
        else snapshot(
            pool_binding_ref=None,
            pool_policy_digest=None,
            cohort=None,
            credit_expires_at=None,
            payg_fallback_allowed=False,
        )
    )
    parsed = QuotaSpendLedger.model_validate(ledger(row, schema))
    decoded = QuotaSpendLedger.model_validate_json(parsed.model_dump_json())
    observed = decoded.quota_snapshots[0]
    assert decoded.schema_version == schema
    for name in ("pool_binding_ref", "pool_policy_digest", "cohort"):
        assert getattr(observed, name) == row[name]
    assert observed.payg_fallback_allowed is False
    assert observed.credit_expires_at == (
        datetime(2026, 12, 5, 4, 38, 42, tzinfo=UTC) if bound else None
    )
    assert observed.admission_compatible is (not bound)
    assert observed.route_id == row["route_id"]


def test_schema1_without_extensions_keeps_legacy_admission():
    parsed = QuotaSpendLedger.model_validate(ledger(snapshot(), 1)).quota_snapshots[0]
    assert parsed.route_id == "codex.headless.full"
    assert parsed.admission_compatible is True
    assert parsed.subscription_quota_state.value == "fresh"
    assert parsed.pool_binding_ref is None
    assert parsed.pool_policy_digest is None
    assert parsed.cohort is None
    assert parsed.credit_expires_at is None
    assert parsed.payg_fallback_allowed is False


@pytest.mark.parametrize("schema", [1, 2])
def test_unknown_sixth_field_still_refuses(schema):
    value = ledger(entitlement(), schema)
    QuotaSpendLedger.model_validate(value)
    value["quota_snapshots"][0]["unrecognized_entitlement"] = "must-refuse"
    with pytest.raises(ValidationError) as caught:
        QuotaSpendLedger.model_validate(value)
    assert [(e["loc"], e["type"]) for e in caught.value.errors()] == [
        (("quota_snapshots", 0, "unrecognized_entitlement"), "extra_forbidden")
    ]


@pytest.mark.parametrize(
    "changes",
    [
        {"pool_binding_ref": None},
        {"pool_policy_digest": None},
        {"cohort": None},
        {"admission_compatible": True},
        {"route_id": "codex.headless.full"},
        {"admission_compatible": True, "route_id": "codex.headless.full"},
    ],
)
def test_pool_binding_requires_complete_non_admitting_evidence(changes):
    with pytest.raises(
        ValidationError, match="entitlement pool evidence is non-admitting"
    ):
        QuotaSnapshot.model_validate(entitlement(**changes))


@pytest.mark.parametrize(
    "field,value",
    [
        ("pool_binding_ref", "a" * 64),
        ("pool_binding_ref", "entitlement:" + "g" * 64),
        ("pool_policy_digest", "b" * 63),
        ("pool_policy_digest", "B" * 64),
        ("cohort", "Weekly"),
        ("cohort", "a" * 97),
        ("pool_binding_ref", 123),
        ("pool_policy_digest", 123),
        ("cohort", 123),
    ],
)
def test_entitlement_field_types_and_shapes_are_strict(field, value):
    with pytest.raises(ValidationError) as caught:
        QuotaSnapshot.model_validate(entitlement(**{field: value}))
    assert [(e["loc"], e["type"]) for e in caught.value.errors()] == [
        (
            (field,),
            "string_type" if isinstance(value, int) else "string_pattern_mismatch",
        )
    ]


def test_credit_expiry_requires_timezone():
    with pytest.raises(ValidationError, match="credit expiry must be timezone-aware"):
        QuotaSnapshot.model_validate(
            entitlement(credit_expires_at="2026-12-05T04:38:42")
        )


@pytest.mark.parametrize("value", [True, 1, 0, "false", "true", None])
def test_payg_never_coerces_to_permission(value):
    with pytest.raises(ValidationError, match="entitlement PAYG forbidden"):
        QuotaSnapshot.model_validate(entitlement(payg_fallback_allowed=value))
