"""Replay partial recovery operations against scripted host feedback."""

from pathlib import Path
from unittest import mock

import pytest
from cache_recovery_helpers import gauges
from cache_recovery_machines import scripted_machine

from buildlimits import recovery_policy as policy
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
    machine = scripted_machine(tmp_path, [gauges()]).machine
    machine.request("starved", 0.0)
    assert machine.state == policy.opening(policy.State(), "starved", 0.0), (
        "the accepted request opens the recorded transaction"
    )
    effects = mock.Mock()
    effects.path = tmp_path / "barrier"
    effects.start.side_effect = SystemdError("refused")
    if restore_fails:
        effects.write.side_effect = OSError("read-only")
    machine.barrier = effects
    machine.cache = effects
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
