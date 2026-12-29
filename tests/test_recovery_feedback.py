"""Replay recovery policy feedback across scripted host boundaries.

The ``cache_recovery`` driver receives accepted, pending and failed results
from scripted cache and manager ports; tests compare the ordered effects and
the transaction snapshot after each result.
"""

import dataclasses as dc
from pathlib import Path
from unittest import mock

import pytest
from cache_recovery_helpers import gauges
from cache_recovery_machines import scripted_machine
from supervisor_helpers import one_slot_supervisor

from buildlimits import (
    cache_recovery,
    recovery_command,
    recovery_outlook,
    recovery_projection,
    recovery_reporting,
)
from buildlimits import recovery_policy as policy
from buildlimits.recovery_starvation import StarvationReading
from buildlimits.recovery_view import RecoveryView
from buildlimits.server_watch import ServerWatch
from buildlimits.systemd import SystemdError


@pytest.mark.parametrize("reading", [1, -1, None, False, 0.0, "live"])
def test_queued_stop_with_no_retained_tokens_still_needs_proof(
    tmp_path: Path, reading: object
) -> None:
    """A queued stop may leave the service live behind an empty ledger."""
    scene = scripted_machine(tmp_path, [gauges()], kind=None)
    machine = scene.machine
    machine.request("manual", 0.0)
    machine.tick(1.0)
    machine.tick(2.0)
    assert scene.cache.verbs == ["stop"], "a stop job is queued"
    assert scene.cache.active, "the job has yet to complete"
    if reading == "live":
        machine.tick(3.0)
    else:
        with mock.patch.object(
            type(machine.cache), "accounted_drain", return_value=reading
        ):
            machine.tick(3.0)
    assert machine.state.phase == "accounting", (
        "only verified integer zero permits start"
    )
    assert scene.cache.marker.exists(), "preserve the durable barrier"
    assert not scene.released, "keep composition disabled"


def _retirement(tmp_path: Path, *, restore_fails: bool) -> policy.State:
    """Replay a denied start after the last retained token was returned.

    Returns
    -------
    policy.State
        State after the full ordered compensation sequence.
    """
    effects = mock.Mock()
    effects.path = tmp_path / "barrier"
    effects.start.side_effect = SystemdError("refused")
    if restore_fails:
        effects.write.side_effect = OSError("read-only")
    machine = dc.replace(
        scripted_machine(tmp_path, [gauges()]).machine,
        cache=effects,
        barrier_factory=lambda _: effects,
        transaction=cache_recovery.Transaction(
            "starved", policy.opening(policy.State(), "starved", 0.0)
        ),
    )
    machine.tick(1.0)
    assert effects.mock_calls == [
        mock.call.clear(),
        mock.call.start(),
        mock.call.write(),
    ], "clear, request start and compensate in that order"
    return machine.state


@pytest.mark.parametrize("restore_fails", [False, True])
def test_retirement_replay_includes_compensation(
    tmp_path: Path, *, restore_fails: bool
) -> None:
    """A refused start and failed restoration each consume their own attempt."""
    first = _retirement(tmp_path, restore_fails=restore_fails)
    assert first == _retirement(tmp_path, restore_fails=restore_fails), "stable replay"
    assert first.attempts == (2 if restore_fails else 1), "count each failure"
    assert first.phase == "quiescing", "failed retirement preserves the hold"


def test_outlook_status_and_pending_queries_do_not_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All read-only projections leave state and effect ports untouched."""
    scene = scripted_machine(tmp_path, [gauges()], roots=1)
    machine = scene.machine
    effect_calls: list[object] = []
    machine.metrics = mock.Mock()
    machine.hold_cache = lambda seconds: effect_calls.append(("hold", seconds))
    machine.release_cache = lambda: effect_calls.append(("release",))
    journal = mock.Mock()
    monkeypatch.setattr(recovery_reporting, "log", journal)
    state = machine.state
    reading = StarvationReading(
        "sccache", "starved", 0.0, 0.0, gauges(), "live_work", False, 0.0
    )

    view = recovery_outlook.project(state, reading)
    snapshot = recovery_outlook.RecoverySnapshot(reading.now, state, view)
    status = recovery_projection.recovery_document(snapshot)

    assert machine.view.outlook(reading.now) == view, (
        "driver delegates to the same view"
    )
    assert recovery_command.describe(machine.view, reading.now) == status, (
        "status is a pure projection"
    )
    assert machine.state == state, "queries preserve the transaction snapshot"
    assert not effect_calls, "queries do not hold or release cache composition"
    machine.metrics.emit.assert_not_called()
    journal.assert_not_called()


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (policy.State("stopping"), True),
        (policy.State("stopping", attempts=policy.RECOVERY_FAILURE_LIMIT), False),
    ],
)
def test_watch_reads_live_snapshots_without_calling_the_driver(
    state: policy.State, expected: bool
) -> None:
    """The watch reports pending work without advancing recovery or effects."""
    with (
        mock.patch.object(ServerWatch, "hold_cache", autospec=True) as hold_cache,
        mock.patch.object(ServerWatch, "release_cache", autospec=True) as release_cache,
        mock.patch(
            "buildlimits.supervisor_wiring.Transaction",
            return_value=cache_recovery.Transaction("manual", state),
        ),
        one_slot_supervisor() as scene,
    ):
        machine = scene.supervisor.recovery
        pending = scene.supervisor.server.automatic_recovery_pending
        transaction = machine.transaction
        snapshot = transaction.state
        with (
            mock.patch.object(
                RecoveryView, "outlook", side_effect=AssertionError("driver query")
            ),
            mock.patch.object(machine.metrics, "emit") as emit,
            mock.patch.object(recovery_reporting, "log") as journal,
        ):
            assert pending() is expected, "the watch projects the live transaction"
        assert machine.transaction is transaction, "the watch preserves its transaction"
        assert transaction.state is snapshot, (
            "the watch preserves the transaction snapshot"
        )
        emit.assert_not_called()
        journal.assert_not_called()
        hold_cache.assert_not_called()
        release_cache.assert_not_called()


@pytest.mark.parametrize("feedback", [policy.Failed, policy.Pending])
def test_recovery_projection_preserves_original_feedback(
    tmp_path: Path, feedback: type[policy.Failed] | type[policy.Pending]
) -> None:
    """The transaction and internal projection preserve the original feedback."""
    machine = scripted_machine(tmp_path, [gauges()]).machine
    assert recovery_command.describe(machine.view, 0.0)["last_fault"] is None, (
        "no fault yet"
    )
    reason = "cache\n\x1b[31mfailed \u2603"
    plan = policy.Plan(policy.State("accounting"), "account")
    machine = dc.replace(
        machine,
        transaction=cache_recovery.Transaction(
            "starved",
            policy.completed_state(plan, feedback(reason), 0.0)[0],
            diagnostic_text=reason,
        ),
    )
    assert machine.state.last_fault is (
        policy.Fault.OPERATION if feedback is policy.Failed else policy.Fault.WAITING
    ), "retain the original observation"
    assert recovery_command.describe(machine.view, 0.0)["last_fault"] == reason, (
        "internal projection keeps raw feedback"
    )
