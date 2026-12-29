"""Diagnostic callbacks cannot change the compiler's admission or result."""

import typing as typ
from threading import Event, Thread

import pytest
from test_adapter_metrics import _connected_adapter

from buildlimits import adapter
from buildlimits.adapter_observation import AdmissionProgress, ProgressPresenter
from buildlimits.heartbeat_writer import MAX_PENDING_NOTICES, ProgressWriter
from buildlimits.protocol import Admitted, Exit, Finished, Queued
from buildlimits.timing import Clock, RetryWait

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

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
    writer = ProgressWriter(None)
    now = [0.0]
    seen: list[str] = []
    replies = iter((Queued(2), Admitted("g", cached=False), Finished(Exit(code=7))))

    def receive(*_args: object, **_kwargs: object) -> object:
        """Advance across each pulse deadline before delivering the next reply."""
        assert writer.wait(5), "preceding callback completed"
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
                writer=writer,
            ),
            retry=RetryWait(clock=Clock(now=lambda: now[0])),
        )
    finally:
        client.close()
        server.close()
    assert writer.wait(5), "last callback completed"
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
    assert progress.presenter.writer.wait(5), "admission callback completed"
    assert seen == [stage, "admitted"], "failed notice leaves admission observable"
    assert progress.schedule.running, "admission still advances the phase"


@pytest.mark.parametrize("stage", ["queued", "active"])
def test_stalled_renderer_does_not_hold_compiler_result(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """The result arrives while the selected callback remains blocked."""
    client, server = _connected_adapter(monkeypatch)
    started, release, completed = Event(), Event(), Event()
    writer = ProgressWriter(None)
    replies = iter((Queued(2), Admitted("g", False), Finished(Exit(code=7))))
    now = [0.0]
    results: list[int] = []

    def render(event: ProgressEvent) -> None:
        """Hold one callback until the adapter has handled completion."""
        if event.stage == stage:
            started.set()
            assert release.wait(5), "test releases blocked renderer"

    def receive(*_args: object, **_kwargs: object) -> object:
        """Wait for preceding output unless the tested renderer is stalled."""
        if stage == "queued" and now[0] >= 2.0:
            assert started.wait(2), "queued callback is held"
        elif not started.is_set():
            assert writer.wait(5), "previous callback drained"
        now[0] += 2.0
        return next(replies)

    def run() -> None:
        """Publish the adapter result independently of callback completion."""
        try:
            results.append(
                adapter.run(
                    adapter.Invocation(
                        ["rustc"],
                        cacheable=False,
                        writer=writer,
                        renderer=render,
                        env={"BUILD_LIMITS_HEARTBEAT_SECS": "1"},
                    ),
                    retry=RetryWait(clock=Clock(now=lambda: now[0])),
                )
            )
        finally:
            completed.set()

    monkeypatch.setattr(adapter, "_next_reply", receive)
    monkeypatch.setattr(adapter.signal, "signal", lambda *_args: None)
    worker = Thread(target=run)
    worker.start()
    try:
        assert started.wait(2), "renderer reached the chosen observation"
        assert completed.wait(1), "compiler result does not wait for renderer"
        assert results == [7], "compiler status remains authoritative"
        assert len(writer._pending) <= MAX_PENDING_NOTICES, "bounded pending notices"
    finally:
        release.set()
        worker.join(5)
        assert writer.wait(5), "released callbacks drain"
        client.close()
        server.close()


def test_rendered_notice_and_terminal_line_share_the_output_queue(
    tmp_path: Path,
) -> None:
    """The existing writer preserves ordering across a blocked formatter."""
    started, release = Event(), Event()

    def render() -> str:
        """Delay the first line without retaining any output-stream lock."""
        started.set()
        assert release.wait(5), "test releases formatter"
        return "notice"

    with (tmp_path / "output").open("w+") as stream:
        writer = ProgressWriter(stream)
        writer.render(render, notice=True)
        try:
            assert started.wait(2), "renderer owns the active output slot"
            for _ in range(MAX_PENDING_NOTICES + 10):
                writer.report("terminal", notice=True)
            assert len(writer._pending) == MAX_PENDING_NOTICES, "fixed queue capacity"
        finally:
            release.set()
            assert writer.wait(5), "output drained"
        stream.seek(0)
        assert (
            stream.read().splitlines()
            == ["notice"] + ["terminal"] * MAX_PENDING_NOTICES
        ), "all accepted lines follow the renderer in offer order"
