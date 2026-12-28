"""Generate recovery interruptions across retries and supervisor restarts.

The ``cache_recovery`` driver runs against scripted cache and manager ports;
generated histories check injected calls, retry state and the durable barrier
before a fresh supervisor reaches the pool boundary.
"""

import tempfile
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from cache_recovery_helpers import (
    CACHE_UNIT,
    OWN_CGROUP,
    CacheState,
    gauges,
    manager_for,
)
from cache_recovery_machines import scripted_machine
from hypothesis import given, settings
from hypothesis import strategies as st

from buildlimits import startup, supervisor
from buildlimits.cache_backend import StartupAccountingError
from buildlimits.config import SupervisorConfig

if typ.TYPE_CHECKING:
    from cache_recovery_machines import ScriptedCache


def _failed_tick(scene: ScriptedCache, now: float, offset: int) -> float:
    """Observe the failed operation and a second poll inside its backoff.

    Returns
    -------
    float
        The next permitted attempt time.
    """
    machine = scene.machine
    previous = machine.state
    machine.tick(now)
    failed = machine.state
    assert failed.phase == previous.phase, "failure cannot advance the phase"
    assert failed.attempts == previous.attempts + 1, "the failed effect ran"
    assert now + offset < failed.next_action, "poll strictly before the next retry"
    machine.tick(now + offset)
    assert machine.state == failed, "backoff keeps the same retry boundary"
    assert not scene.released, "failed operations cannot enable caching"
    return failed.next_action


def _reach_accounting(scene: ScriptedCache, offsets: list[int]) -> float:
    """Replay failed barrier writes followed by an accepted stop.

    Returns
    -------
    float
        Time of the first accounting poll.
    """
    machine = scene.machine
    now = 1.0
    machine.request("manual", 0.0)
    with mock.patch.object(
        type(machine.barrier), "write", side_effect=OSError
    ) as write:
        for offset in offsets:
            now = _failed_tick(scene, now, offset)
        assert write.call_count == len(offsets), "one write per due attempt"
    assert not scene.cache.verbs, "no stop behind an absent barrier"
    machine.tick(now)
    machine.tick(now + 1)
    assert scene.cache.verbs == ["stop"], "a durable write permits stop"
    return now + 2


def _interrupt(scene: ScriptedCache, now: float, offset: int, bad: object) -> None:
    """Lose accounting proof and then fail to clear after verified emptiness."""
    machine = scene.machine
    with mock.patch.object(
        type(machine.cache), "accounted_drain", return_value=bad
    ) as probe:
        now = _failed_tick(scene, now, offset)
        probe.assert_called_once_with()
        assert machine.state.phase == "accounting", "bad evidence never permits restart"
        scene.cache.active = False
        probe.return_value = 0
        machine.tick(now)
    assert machine.state.phase == "restarting", "verified absence permits clearance"
    with mock.patch.object(
        type(machine.barrier), "clear", side_effect=OSError
    ) as clear:
        _failed_tick(scene, now + 1, offset)
        clear.assert_called_once_with()
    assert scene.cache.verbs == ["stop"], "clear failure precludes start"


def _restart(marker: Path, *, unavailable: bool) -> None:
    """Start a fresh supervisor up to the point where it would open the pool."""
    state = CacheState(active=False, marker=marker, manager_down=unavailable)
    settings_ = SupervisorConfig(
        cache_mode="sccache", sccache_unit=CACHE_UNIT, recovery_marker=marker
    )
    owner = supervisor.Supervisor(settings_, manager_for(state))
    with (
        owner.selector,
        mock.patch.object(startup, "drain_slice", return_value=0),
        mock.patch.object(
            supervisor, "TokenPool", side_effect=InterruptedError
        ) as pool,
    ):
        assert owner.recovery.state.phase == "idle", "no stale retry is resumed"
        if unavailable:
            with pytest.raises(StartupAccountingError):
                owner.start(OWN_CGROUP)
            pool.assert_not_called()
            assert marker.exists() and not state.verbs, "unknown work blocks restart"
        else:
            with pytest.raises(InterruptedError):
                owner.start(OWN_CGROUP)
            pool.assert_called_once()
            assert state.verbs == ["start"], "reclaim once after startup proof"
            assert not marker.exists(), "the new owner cleared the marker"


@pytest.mark.parametrize("bad", [None, False, -1, 1, "0"])
@settings(max_examples=10, deadline=None)
@given(
    offsets=st.lists(st.integers(1, 29), min_size=1, max_size=4),
    interruptions=st.integers(1, 3),
)
def test_interrupted_recovery_replays_the_durable_barrier(
    bad: object, offsets: list[int], interruptions: int
) -> None:
    """A fresh driver inherits only the barrier after partial host failure."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        original = scripted_machine(root, [gauges()], kind=None)
        now = _reach_accounting(original, offsets)
        _interrupt(original, now, offsets[-1], bad)
        assert original.cache.marker.exists(), "the interrupted barrier persists"
        for _ in range(interruptions):
            _restart(original.cache.marker, unavailable=True)
        _restart(original.cache.marker, unavailable=False)
