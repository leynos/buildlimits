"""Diagnostic callbacks cannot change the compiler's admission or result."""

import socket
import typing as typ
from threading import Event

import pytest
from adapter_doubles import send_admitted_exit
from progress_test_helpers import run_progress_exchange

from buildlimits import adapter
from buildlimits.adapter_observation import (
    AdmissionProgress,
    ProgressPresenter,
    RendererExecution,
)
from buildlimits.heartbeat_writer import MAX_PENDING_NOTICES, Delivery, ProgressWriter
from buildlimits.metrics import Metrics
from buildlimits.progress_loss import LossCause
from buildlimits.protocol import Exit, Finished, Queued, encode_reply

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from conftest import RecordingSink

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


def _run_framed_exchange(
    monkeypatch: pytest.MonkeyPatch,
    renderer: cabc.Callable[[ProgressEvent], str | None],
    *,
    stalled: str | None = None,
    metrics: Metrics | None = None,
) -> int:
    """Drive real replies through the adapter while observing public callbacks.

    Returns
    -------
    int
        The compiler result from the framed exchange.
    """
    writer = ProgressWriter(None)
    observed = {stage: Event() for stage in ("waiting", "queued", "admitted", "active")}
    failures = []

    def render(event: ProgressEvent) -> str | None:
        """Expose callback arrival before invoking the selected fault."""
        if event.stage in observed:
            observed[event.stage].set()
        return renderer(event)

    def supervise(server: socket.socket) -> None:
        """Send completion while the selected callback can still be blocked."""
        try:
            assert observed["waiting"].wait(5), "initial transport wait observed"
            server.sendall(encode_reply(Queued(2)))
            assert observed["queued"].wait(5), "queue callback reached"
            if stalled != "queued":
                assert writer.wait(5), "queued callback drained"
            send_admitted_exit(server, code=None)
            if stalled != "queued":
                assert observed["active"].wait(5), "compiler pulse reached"
            if stalled is None:
                assert writer.wait(5), "callbacks completed before result finalization"
            server.sendall(encode_reply(Finished(Exit(code=7))))
        except (AssertionError, OSError) as error:
            failures.append(error)
            server.shutdown(socket.SHUT_WR)

    result = run_progress_exchange(
        monkeypatch,
        adapter.Presentation(writer=writer, renderer=render),
        supervise,
        metrics,
    )
    assert not failures, failures
    return result


@pytest.mark.parametrize("stage", ["queued", "waiting", "active"])
def test_renderer_failure_preserves_compiler_result(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """An arbitrary formatter fault leaves the real reply loop running."""
    seen: list[str] = []
    result = _run_framed_exchange(monkeypatch, _failing_renderer(stage, seen))
    assert stage in seen, "the failure boundary was reached"
    assert result == 7, "compiler exit status survives diagnostic failure"


@pytest.mark.parametrize("stage", ["busy", "restarting"])
def test_retry_notice_renderer_failure_preserves_next_observation(stage: str) -> None:
    """An unsuccessful retry notice cannot block later admission observations."""
    seen: list[str] = []

    render = _failing_renderer(stage, seen)

    progress = AdmissionProgress(
        "probe",
        1,
        presenter=ProgressPresenter(
            renderer=render, execution=RendererExecution.WORKER
        ),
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
    started, release, completed = Event(), Event(), Event()

    def render(event: ProgressEvent) -> None:
        """Hold one callback until the adapter has handled completion."""
        if event.stage == stage:
            started.set()
            try:
                assert release.wait(5), "test releases blocked renderer"
            finally:
                completed.set()

    try:
        result = _run_framed_exchange(monkeypatch, render, stalled=stage)
        assert started.is_set(), "renderer reached the chosen observation"
        assert not completed.is_set(), "result precedes renderer completion"
        assert result == 7, "compiler status remains authoritative"
    finally:
        release.set()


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
            deliveries = [
                writer.report("terminal", notice=True)
                for _ in range(MAX_PENDING_NOTICES + 10)
            ]
            assert (
                deliveries
                == [Delivery.ACCEPTED] * MAX_PENDING_NOTICES + [Delivery.DROPPED] * 10
            ), "only the bounded number of notices is accepted"
        finally:
            release.set()
            assert writer.wait(5), "output drained"
        stream.seek(0)
        assert (
            stream.read().splitlines()
            == ["notice"] + ["terminal"] * MAX_PENDING_NOTICES
        ), "all accepted lines follow the renderer in offer order"


def test_formatter_fault_is_known_loss_while_silence_is_not() -> None:
    """A completed failed callback records loss without counting silent jobs."""

    def fail() -> str:
        """Refuse formatting before any bytes are available."""
        raise LookupError("renderer exploded")

    writer = ProgressWriter(None)
    writer.render(fail)
    assert writer.wait(5), "failed callback completed"
    assert writer.loss_summary.dropped == 1, "known formatter loss counted"
    assert writer.loss_summary.dominant_cause is LossCause.RENDER_EXCEPTION, (
        "formatter failures have their own bounded cause"
    )
    writer.render(lambda: None)
    assert writer.wait(5), "silent callback completed"
    assert writer.dropped == 1, "silence offers no output"


@pytest.mark.parametrize("line", ["observation", None])
def test_completed_callback_without_stream_counts_only_output(line: str | None) -> None:
    """An observer still runs without a stream, with loss only for actual output."""
    calls = []

    def render() -> str | None:
        """Observe execution and return the selected presentation."""
        calls.append("called")
        return line

    writer = ProgressWriter(None)
    writer.render(render)
    assert writer.wait(5), "callback completed before inspecting its losses"
    assert calls == ["called"], "missing output never suppresses observation"
    assert writer.dropped == int(line is not None), "silent observations lose no line"
    expected = None if line is None else LossCause.NO_STREAM
    assert writer.loss_summary.dominant_cause is expected, "fixed missing-stream cause"


def test_finished_summary_counts_completed_rendered_output(
    monkeypatch: pytest.MonkeyPatch, metric_sink: RecordingSink
) -> None:
    """Completion reports an admitted callback whose missing output is already known."""

    def render(event: ProgressEvent) -> str | None:
        """Offer a single admission line and keep other observations silent."""
        return "admitted" if event.stage == "admitted" else None

    result = _run_framed_exchange(
        monkeypatch, render, metrics=Metrics(metric_sink, source="adapter")
    )
    assert result == 7, "diagnostic loss preserves the compiler result"
    record = metric_sink.records[0]
    assert record["BUILD_LIMITS_PROGRESS_DROPPED"] == "1", "one completed output lost"
    assert record["BUILD_LIMITS_PROGRESS_LOSS_CAUSE"] == "no_stream", "fixed cause"


@pytest.mark.parametrize("cut", [2, 8], ids=["header", "body"])
def test_partial_reply_keeps_active_pulses(
    monkeypatch: pytest.MonkeyPatch, cut: int
) -> None:
    """A frame delayed beyond one interval preserves its bytes and active pulse."""
    active = Event()
    pulsed_before_completion = []
    frame = encode_reply(Finished(Exit(7)))
    writer = ProgressWriter(None)

    def render(event: ProgressEvent) -> None:
        """Observe the periodic active stage while the reply remains incomplete."""
        if event.stage == "active":
            active.set()

    def supervise(server: socket.socket) -> None:
        """Delay the rest until an active pulse, then always complete the frame."""
        send_admitted_exit(server, code=None)
        server.sendall(frame[:cut])
        pulsed_before_completion.append(active.wait(1))
        server.sendall(frame[cut:])

    result = run_progress_exchange(
        monkeypatch,
        adapter.Presentation(writer=writer, renderer=render),
        supervise,
    )
    assert result == 7, "decoded compiler result preserves the full frame"
    assert pulsed_before_completion == [True], "pulse precedes the delayed remainder"
    assert writer.wait(5), "callbacks complete before test teardown"
