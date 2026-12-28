"""Check typed recovery acceptance and replay snapshots.

The tests exercise ``CacheRecovery.request`` and ``Transaction`` through the
scripted machine fixture, asserting command outcomes without a status query.
"""

from pathlib import Path
from unittest import mock

from cache_recovery_machines import machine_for

from buildlimits.cache_recovery import Transaction
from buildlimits.recovery_policy import State
from buildlimits.recovery_view import RecoveryView


def test_request_does_not_read_status(tmp_path: Path) -> None:
    """An accepted or refused command must not invoke a query."""
    machine, _ = machine_for(tmp_path)
    with mock.patch.object(
        RecoveryView, "describe", side_effect=AssertionError("query")
    ):
        first = machine.request("manual", 0.0)
        second = machine.request("manual", 1.0)
    assert first.opened and not first.blocked, "the first request opens recovery"
    assert not second.opened and not second.blocked, (
        "the second joins existing recovery"
    )


def test_transaction_constructor_keeps_explicit_snapshot() -> None:
    """Replay can start with the actual immutable state before host feedback."""
    state = State("stopping", attempts=2)
    transaction = Transaction("manual", state)
    assert transaction.state is state, "construction preserves snapshot identity"


def test_projection_has_no_effect_dependencies(tmp_path: Path) -> None:
    """Reading the separate view must not issue barrier or cache operations."""
    import dataclasses as dc

    effects = mock.Mock()
    machine = dc.replace(
        machine_for(tmp_path)[0],
        cache=effects,
        barrier_factory=lambda _: effects,
        hold_cache=effects.hold,
        release_cache=effects.release,
    )
    machine.view.describe(0.0)
    RecoveryView.outlook(machine.view, 0.0)
    assert not effects.mock_calls, (
        "projection cannot write, stop, start, hold or release"
    )
