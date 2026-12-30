"""Check typed offer preparation before adapter entry effects.

prepare_handoff in adapter_invocation distinguishes invalid offers, unavailable
custodians and descriptors that cannot be marked close-on-exec. These tests
inject the read and marking boundaries and check success or refusal without
mutating environment variables or starting compiler helpers.
"""

import os
import socket
import tempfile
from unittest import mock

import pytest

from buildlimits import adapter_invocation, lease_offer
from buildlimits.lease_handoff import LeaseHandoff


def _prepare_offer(
    monkeypatch: pytest.MonkeyPatch, read: mock.Mock
) -> LeaseHandoff | adapter_invocation.LeasePreflightFailure | None:
    """Check that preflight reads the offered environment once and preserves it."""
    env = {lease_offer.LEASES: "v1:7", lease_offer.CONTROL: "v1:8"}
    original = dict(env)
    monkeypatch.setattr(adapter_invocation, "read_handoff", read)

    outcome = adapter_invocation.prepare_handoff(env)

    assert env == original, "preflight leaves environment mutation to the entry"
    read.assert_called_once_with(env)
    return outcome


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
    outcome = _prepare_offer(monkeypatch, mock.Mock(side_effect=error))

    assert outcome is getattr(adapter_invocation.LeasePreflightFailure, failure), (
        "the entry boundary receives a bounded typed failure"
    )


@pytest.mark.parametrize("fails", [False, True], ids=["marked", "descriptor-failure"])
def test_preflight_marks_the_validated_offer_without_changing_the_environment(
    monkeypatch: pytest.MonkeyPatch,
    fails: bool,
) -> None:
    """Return the offer only when its inheritance flags were updated."""
    handoff = LeaseHandoff(locks=(7,), control=8)
    error = OSError("cannot update descriptor flags") if fails else None
    mark = mock.Mock(side_effect=error)
    monkeypatch.setattr(adapter_invocation, "mark_handoff_close_on_exec", mark)

    outcome = _prepare_offer(monkeypatch, mock.Mock(return_value=handoff))

    expected = (
        adapter_invocation.LeasePreflightFailure.DESCRIPTOR_UNAVAILABLE
        if fails
        else handoff
    )
    assert outcome is expected, "only a marked offer may cross the entry boundary"
    mark.assert_called_once_with(handoff)


def test_offer_boundary_accepts_an_injected_role_inspector() -> None:
    """Text parsing completes without touching the process descriptor table."""
    inspector = mock.Mock()
    handoff = lease_offer.read_handoff(
        {lease_offer.LEASES: "v1:7,9", lease_offer.CONTROL: "v1:11"},
        inspector=inspector,
    )
    assert handoff == LeaseHandoff((7, 9), 11), "return typed parsed identities"
    inspector.assert_called_once_with((7, 9), 11)


@pytest.mark.parametrize("has_handoff", [False, True])
def test_environment_cleanup_preserves_unrelated_values(*, has_handoff: bool) -> None:
    """Only a prepared strict offer is consumed before compiler resolution."""
    from buildlimits.lease_offer import CONTROL, LEASES

    env = {
        CONTROL: "v1:11",
        LEASES: "v1:7,9",
        "CARGO_MAKEFLAGS": "jobserver",
        "OTHER": "kept",
    }
    original = env.copy()
    handoff = LeaseHandoff((7, 9), 11) if has_handoff else None
    adapter_invocation.consume_handoff_environment(env, handoff)
    expected = {
        key: value
        for key, value in original.items()
        if not has_handoff or key not in {CONTROL, LEASES}
    }
    assert env == expected, "consume strict variables only after successful preparation"
    adapter_invocation.consume_handoff_environment(env, handoff)
    assert env == expected, "cleanup remains safe when the strict variables are absent"


def test_real_preflight_marks_only_offered_rights() -> None:
    """An accepted control and regular file close on exec, preserving the peer."""
    control, peer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with control, peer, tempfile.TemporaryFile() as lock:
        inherited = True
        os.set_inheritable(lock.fileno(), inherited)
        control.set_inheritable(inherited)
        peer.set_inheritable(inherited)
        env = {
            lease_offer.LEASES: f"v1:{lock.fileno()}",
            lease_offer.CONTROL: f"v1:{control.fileno()}",
        }
        outcome = adapter_invocation.prepare_handoff(env)
        assert outcome == LeaseHandoff((lock.fileno(),), control.fileno()), outcome
        assert not os.get_inheritable(lock.fileno()), "the lock stays with the adapter"
        assert not control.get_inheritable(), "the compiler cannot inherit control"
        assert peer.get_inheritable(), "unrelated sockets remain untouched"
