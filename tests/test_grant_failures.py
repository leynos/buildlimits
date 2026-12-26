"""An unassigned grant is conserved even if health effects cannot complete."""

import typing as typ
from unittest import mock

import pytest
from pool_helpers import FakePool
from request_helpers import launch_pending

from buildlimits.config import SupervisorConfig
from buildlimits.effects import Terminate
from buildlimits.pool import Token
from buildlimits.supervisor import Supervisor

if typ.TYPE_CHECKING:
    from buildlimits.pool_port import PoolPort


def test_queued_refusal_clock_failure_does_not_lose_delivered_grant() -> None:
    """The supervisor, watch and request collection share one failing clock."""
    failed = False

    def clock() -> float:
        """Fail after all collaborators have captured the same clock."""
        if failed:
            raise OSError("shared clock unavailable")
        return 0.0

    supervisor = Supervisor(SupervisorConfig(), clock=clock)
    with supervisor.selector:
        supervisor.admission.submit(1)
        supervisor.requests.pending[1] = launch_pending(("rustc", "fixture.rs"))
        pool = FakePool(wake_fd=-1, scripted=[Token(b"grant")], outstanding=1)
        supervisor.pool = typ.cast("PoolPort", pool)
        failed = True
        with pytest.raises(OSError, match="shared clock"):
            supervisor._pool_events()
        assert pool.returned == [b"grant"], "the unlaunched grant is returned once"
        assert not supervisor.admission.groups, "no compiler was launched"
        assert not supervisor.admission.token_requested, (
            "the delivered read has settled"
        )
        assert not supervisor.requests.pending, (
            "failed refusal still releases its request"
        )


def test_termination_failure_does_not_lose_unassigned_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing cancellation retains the running grant and returns the new one."""
    supervisor = Supervisor(SupervisorConfig(), clock=lambda: 0.0)

    def unavailable(*_args: object) -> bool:
        """Refuse the cache observation before the new grant is assigned."""
        raise ValueError("unavailable observation")

    failed_termination = mock.Mock(side_effect=RuntimeError("termination failed"))
    with supervisor.selector:
        supervisor.admission.submit(1)
        supervisor.admission.token_arrived(b"running")
        pool = FakePool(wake_fd=-1, scripted=[Token(b"grant")], outstanding=2)
        supervisor.pool = typ.cast("PoolPort", pool)
        monkeypatch.setattr(type(supervisor.server), "cache_allowed", unavailable)
        supervisor._effect_handlers[Terminate] = failed_termination
        with pytest.raises(RuntimeError, match="termination failed"):
            supervisor._pool_events()
        assert pool.returned == [b"grant"], "the new grant is returned once"
        assert supervisor.admission.groups["g1"].token == b"running", (
            "failed termination cannot return the running group's token"
        )
