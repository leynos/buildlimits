"""Check typed recovery acceptance and replay snapshots.

The tests exercise ``CacheRecovery.request`` and ``Transaction`` through the
scripted machine fixture, asserting command outcomes without a status query.
"""

from pathlib import Path
from unittest import mock

import pytest
from cache_recovery_machines import machine_for

from buildlimits import recovery_command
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
    recovery_command.describe(machine.view, 0.0)
    RecoveryView.outlook(machine.view, 0.0)
    assert not effects.mock_calls, (
        "projection cannot write, stop, start, hold or release"
    )


def test_command_response_owns_request_then_projection(tmp_path: Path) -> None:
    """The request adapter commands first and observes the same instant second."""
    from buildlimits.cache_recovery import CacheRecovery, RequestOutcome

    machine, _ = machine_for(tmp_path)
    operations = mock.Mock()
    operations.request.return_value = RequestOutcome(opened=False)
    operations.describe.return_value = {"phase": "idle"}
    with (
        mock.patch.object(CacheRecovery, "request", operations.request),
        mock.patch.object(recovery_command, "describe", operations.describe),
    ):
        document = recovery_command.request_status(machine, 10.0)
    assert operations.mock_calls == [
        mock.call.request("manual", 10.0),
        mock.call.describe(machine.view, 10.0),
    ], "the adapter commands before observing the same instant"
    assert document == {"phase": "idle", "blocked": ""}, (
        "combine the observed phase and the command outcome"
    )


def test_read_view_returns_typed_snapshot_before_command_projection(
    tmp_path: Path,
) -> None:
    """The observation boundary retains transaction identity and raw fault text."""
    from buildlimits.recovery_outlook import RecoverySnapshot

    machine, _ = machine_for(tmp_path)
    observed = machine.view.describe(4.0)
    assert isinstance(observed, RecoverySnapshot), (
        "the view returns a typed observation"
    )
    assert observed.state is machine.transaction.state, "retain the immutable state"
    assert observed.now == pytest.approx(4.0), "retain the observation instant"
    assert (
        recovery_command.describe(machine.view, 4.0)["phase"] == observed.state.phase
    ), "the command adapter owns dictionary projection"
