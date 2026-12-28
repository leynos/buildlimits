"""Diagnostic callbacks cannot change the compiler's admission or result."""

import typing as typ

import pytest
from test_adapter_metrics import _connected_adapter

from buildlimits import adapter
from buildlimits.adapter_observation import AdmissionProgress, ProgressPresenter
from buildlimits.protocol import Admitted, Exit, Finished, Queued
from buildlimits.timing import Clock, RetryWait

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.adapter_progress import ProgressEvent


def _failing_renderer(
    stage: str, seen: list[str]
) -> cabc.Callable[[ProgressEvent], None]:
    """Record every stage and fail only at the requested boundary."""

    def render(event: ProgressEvent) -> None:
        """Fail at the chosen diagnostic boundary."""
        seen.append(event.stage)
        if event.stage == stage:
            msg = "formatter failure"
            raise LookupError(msg)

    return render


@pytest.mark.parametrize("stage", ["queued", "waiting", "active"])
def test_renderer_failure_preserves_compiler_result(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """An arbitrary formatter fault leaves the real reply loop running."""
    client, server = _connected_adapter(monkeypatch)
    now = [0.0]
    seen: list[str] = []
    replies = iter((Queued(2), Admitted("g", cached=False), Finished(Exit(code=7))))

    def receive(*_args: object, **_kwargs: object) -> object:
        """Advance across each pulse deadline before delivering the next reply."""
        now[0] += 2.0
        return next(replies)

    render = _failing_renderer(stage, seen)

    monkeypatch.setattr(adapter, "_next_reply", receive)
    try:
        result = adapter.run(
            adapter.Invocation(
                ["rustc"],
                cacheable=False,
                env={"BUILD_LIMITS_HEARTBEAT_SECS": "1"},
                renderer=render,
            ),
            retry=RetryWait(clock=Clock(now=lambda: now[0])),
        )
    finally:
        client.close()
        server.close()
    assert stage in seen, "the failure boundary was reached"
    assert result == 7, "compiler exit status survives diagnostic failure"


@pytest.mark.parametrize("stage", ["busy", "restarting"])
def test_retry_notice_renderer_failure_preserves_next_observation(stage: str) -> None:
    """An unsuccessful retry notice cannot block later admission observations."""
    seen: list[str] = []

    render = _failing_renderer(stage, seen)

    progress = AdmissionProgress(
        "probe", 1, presenter=ProgressPresenter(renderer=render)
    )
    progress.report_queue(typ.cast("typ.Literal['busy', 'restarting']", stage))
    progress.report_admission(None)
    assert seen == [stage, "admitted"], "failed notice leaves admission observable"
    assert progress.schedule.running, "admission still advances the phase"
