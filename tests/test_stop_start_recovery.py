"""Transient reporting setup failures preserve the original stop schedule."""

import typing as typ
from unittest import mock

import pytest
from request_helpers import crate_pending
from test_supervisor_stop_report import DRAIN
from test_supervisor_stop_report import world as world

from buildlimits import stop_report_wiring
from buildlimits.replies import Queued

if typ.TYPE_CHECKING:
    import test_supervisor_stop_report as reports


@pytest.mark.parametrize("binding", ["port", "sinks", "start"])
@pytest.mark.parametrize("immediate", [False, True])
def test_reporting_recovers_on_original_stop_schedule(
    world: reports.World,
    monkeypatch: pytest.MonkeyPatch,
    binding: str,
    immediate: bool,
) -> None:
    """Recovered bindings report both deadlines and preserve queue stages."""
    supervisor = world.supervisor
    world.now[0] = 17.0
    owner, name = (
        (supervisor, "_report_port")
        if binding == "port"
        else (stop_report_wiring, binding)
    )
    with monkeypatch.context() as transient:
        transient.setattr(owner, name, mock.Mock(side_effect=ValueError("private")))
        if immediate:
            supervisor.request_stop()
        else:
            supervisor.request_graceful_stop()
        supervisor._tick()
    assert supervisor.stop_watch.started_at == pytest.approx(17.0), (
        "start before fallible setup"
    )
    notify = mock.Mock()
    monkeypatch.setattr(supervisor.requests, "notify", notify)
    # Immediate shutdown refuses waiters. Only a graceful drain retains them.
    if not immediate:
        supervisor.requests.pending[10] = crate_pending(10)
        supervisor._apply(supervisor.admission.submit(10))
        notify.reset_mock()
    for seconds, stage in ((DRAIN, "slow"), (5 * DRAIN, "blocked")):
        world.tick_at(17.0 + seconds)
        status = supervisor.status()
        assert status["stop_stage"] == stage, "status retains the original deadline"
        assert world.progress_records()[-1] == (stage, seconds), (
            "the recovered publication uses the original elapsed time"
        )
        if immediate:
            notify.assert_not_called()
        else:
            notify.assert_called_once_with(10, Queued(0, stage))
            notify.reset_mock()
    assert supervisor.stop_watch.started_at == pytest.approx(17.0), (
        "recovery cannot restart time"
    )
    assert world.groups.terminated == (["g1"] if immediate else []), (
        "report recovery preserves the requested compiler disposition"
    )
