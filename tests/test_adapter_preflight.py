"""Test typed lease-offer outcomes before adapter entry effects."""

from unittest import mock

import pytest

from buildlimits import adapter_invocation
from buildlimits.lease_custody import LeaseHandoff


@pytest.mark.parametrize(
    ("error", "failure"),
    [
        (ValueError("invalid"), "INVALID_OFFER"),
        (OSError("unavailable"), "CUSTODIAN_UNAVAILABLE"),
    ],
    ids=["invalid-offer", "custodian-unavailable"],
)
def test_preflight_returns_a_typed_offer_read_failure_without_mutation(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    failure: str,
) -> None:
    """Offer parsing failures become typed outcomes without changing input."""
    env = {"BUILD_RESOURCE_LEASES": "7", "BUILD_RESOURCE_LEASE_CONTROL": "8"}
    original = dict(env)
    read = mock.Mock(side_effect=error)
    monkeypatch.setattr(adapter_invocation, "read_handoff", read)

    outcome = adapter_invocation.preflight_handoff(env)

    assert outcome is getattr(adapter_invocation.LeasePreflightFailure, failure), (
        "the entry boundary receives a bounded typed failure"
    )
    assert env == original, "preflight leaves environment mutation to the entry"
    read.assert_called_once_with(env)


@pytest.mark.parametrize("fails", [False, True], ids=["marked", "descriptor-failure"])
def test_preflight_marks_the_validated_offer_without_changing_the_environment(
    monkeypatch: pytest.MonkeyPatch,
    fails: bool,
) -> None:
    """Return the offer only when its inheritance flags were updated."""
    handoff = LeaseHandoff(locks=(7,), control=8)
    env = {"BUILD_RESOURCE_LEASES": "7", "BUILD_RESOURCE_LEASE_CONTROL": "8"}
    original = dict(env)
    monkeypatch.setattr(adapter_invocation, "read_handoff", lambda _env: handoff)
    error = OSError("cannot update descriptor flags") if fails else None
    mark = mock.Mock(side_effect=error)
    monkeypatch.setattr(adapter_invocation, "mark_handoff_close_on_exec", mark)

    outcome = adapter_invocation.preflight_handoff(env)

    expected = (
        adapter_invocation.LeasePreflightFailure.DESCRIPTOR_UNAVAILABLE
        if fails
        else handoff
    )
    assert outcome is expected, "only a marked offer may cross the entry boundary"
    assert env == original, "preflight leaves environment mutation to the entry"
    mark.assert_called_once_with(handoff)
