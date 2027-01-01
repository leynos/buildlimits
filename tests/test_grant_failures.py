"""An unassigned grant is conserved even if health effects cannot complete."""

import contextlib
import socket
import typing as typ
from unittest import mock

import pytest
from pool_helpers import FakePool
from request_helpers import launch_pending

from buildlimits.admission import CachePermission
from buildlimits.config import SupervisorConfig
from buildlimits.effects import Terminate
from buildlimits.pool import Token
from buildlimits.protocol import Exit, Refused, decode_reply, recv_frame
from buildlimits.supervisor import Supervisor

if typ.TYPE_CHECKING:
    from buildlimits.pool_port import PoolPort


@pytest.mark.parametrize("waiters", [1, 3])
def test_queued_refusal_clock_failure_does_not_lose_delivered_grant(
    waiters: int,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The supervisor, watch and request collection share one failing clock."""
    failed = False

    def clock() -> float:
        """Fail after all collaborators have captured the same clock."""
        if failed:
            raise OSError("shared clock unavailable")
        return 0.0

    supervisor = Supervisor(SupervisorConfig(), clock=clock)
    with supervisor.selector, contextlib.ExitStack() as stack:
        clients = []
        for request_id in range(1, waiters + 1):
            entry = launch_pending(("rustc", "fixture.rs"))
            entry.request_id = request_id
            client, server = socket.socketpair()
            clients.append(stack.enter_context(client))
            entry.conn = stack.enter_context(server)
            client.settimeout(1)
            supervisor.requests.pending[request_id] = entry
            supervisor.admission.submit(request_id)
        pool = FakePool(wake_fd=-1, scripted=[Token(b"grant")], outstanding=1)
        supervisor.pool = typ.cast("PoolPort", pool)
        failed = True
        supervisor._pool_events()
        warnings = capsys.readouterr().err
        assert warnings.count("request_finished (OSError)") == 1, (
            "failed refusals share a bounded clock diagnostic"
        )
        for client in clients:
            frame = recv_frame(client)
            assert frame is not None, "every connected waiter receives a reply"
            assert isinstance(decode_reply(frame[0]), Refused), "terminal refusal"
        assert supervisor.exit_status == 1, "unhealthy shutdown can finish"
        assert not supervisor.admission.queue, "no waiter is stranded"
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
        supervisor.admission.token_arrived(
            b"running", cache_permitted=CachePermission.PERMITTED
        )
        pool = FakePool(wake_fd=-1, scripted=[Token(b"grant")], outstanding=2)
        supervisor.pool = typ.cast("PoolPort", pool)
        monkeypatch.setattr(type(supervisor.server), "cache_allowed", unavailable)
        supervisor._effect_handlers[Terminate] = failed_termination
        with pytest.raises(RuntimeError, match="termination failed"):
            supervisor._pool_events()
        assert (
            supervisor.health_reason
            == "cache permission observation failed: ValueError"
        ), "diagnostics identify the bounded failure class without exception text"
        assert pool.returned == [b"grant"], "the new grant is returned once"
        assert supervisor.admission.groups["g1"].token == b"running", (
            "failed termination cannot return the running group's token"
        )


@pytest.mark.parametrize("ending", ["finish", "refuse", "cancel_queued"])
def test_request_completion_survives_missing_diagnostic_clock(ending: str) -> None:
    """All terminal paths reclaim ownership without manufacturing a duration."""
    supervisor = Supervisor(SupervisorConfig(), clock=lambda: 0.0)

    def unavailable() -> float:
        """Make only the final observation source unavailable."""
        raise OSError("diagnostic clock unavailable")

    with supervisor.selector:
        supervisor.requests.pending[1] = launch_pending(("rustc", "fixture.rs"))
        supervisor.requests.clock = unavailable
        supervisor.requests.metrics = metrics = mock.Mock()
        match ending:
            case "finish":
                supervisor.requests.finish(1, Exit(code=0))
            case "refuse":
                supervisor.requests.refuse(1, "unhealthy")
            case "cancel_queued":
                supervisor.requests.cancel_queued(1)
        assert not supervisor.requests.pending, "terminal request ownership is released"
        assert "request_finished" not in [
            call.args[0] for call in metrics.emit.call_args_list
        ], "no duration is manufactured without the clock"
