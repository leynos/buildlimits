"""Recovery commands report acceptance independently of their status projection."""

from pathlib import Path
from unittest import mock

from cache_recovery_machines import machine_for

from buildlimits.cache_recovery import CacheRecovery, Transaction
from buildlimits.recovery_policy import State


def test_request_does_not_read_status(tmp_path: Path) -> None:
    """An accepted or refused command must not invoke a query."""
    machine, _ = machine_for(tmp_path)
    with mock.patch.object(
        CacheRecovery, "describe", side_effect=AssertionError("query")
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
