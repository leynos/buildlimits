"""Invocation-local signal handlers restore the caller's dispositions."""

import contextlib
import signal
import typing as typ

import pytest

from buildlimits.adapter_connection import AdapterError
from buildlimits.adapter_signals import SIGNALS, observe_signals
from buildlimits.framing import ProtocolError

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import types


@pytest.fixture
def known_handler() -> cabc.Iterator[
    cabc.Callable[[int, types.FrameType | None], None]
]:
    """Install known signal dispositions and restore the test process's originals.

    Yields
    ------
    Callable[[int, FrameType | None], None]
        The known disposition installed for every observed signal.
    """
    previous = {number: signal.getsignal(number) for number in SIGNALS}

    def handler(_number: int, _frame: types.FrameType | None) -> None:
        """Provide a recognizable disposition without delivering any signal."""

    try:
        for number in SIGNALS:
            signal.signal(number, handler)
        yield handler
    finally:
        for number, original in previous.items():
            signal.signal(number, original)


@pytest.mark.parametrize("exceptional", [False, True], ids=["normal", "exception"])
def test_observe_signals_restores_handlers(
    exceptional: bool,
    known_handler: cabc.Callable[[int, types.FrameType | None], None],
) -> None:
    """Temporary handlers restore known dispositions on either context exit."""
    expected_exit = (
        pytest.raises(RuntimeError, match="invocation failed")
        if exceptional
        else contextlib.nullcontext()
    )
    with expected_exit, observe_signals(lambda: None):
        assert all(
            callable(handler := signal.getsignal(number))
            and handler is not known_handler
            for number in SIGNALS
        ), "every observed signal has a temporary cancellation handler"
        if exceptional:
            msg = "invocation failed"
            raise RuntimeError(msg)
    assert all(signal.getsignal(number) is known_handler for number in SIGNALS), (
        "the caller's known signal handlers are restored"
    )


@pytest.mark.parametrize(
    ("error", "stage"),
    [
        pytest.param(KeyboardInterrupt, "cancelled", id="keyboard-interrupt"),
        pytest.param(OSError, "failed", id="os-error"),
        pytest.param(AdapterError, "failed", id="adapter-error"),
        pytest.param(ProtocolError, "failed", id="protocol-error"),
    ],
)
def test_progress_lifecycle_leaves_signal_handlers_unchanged(
    error, stage, known_handler, progress_capture
) -> None:
    """Lifecycle handling leaves signal installation to the adapter boundary."""
    from functools import partial
    from unittest import mock

    from buildlimits.adapter_lifecycle import observe_progress
    from buildlimits.adapter_observation import (
        AdmissionProgress,
        ProgressPresenter,
        report_transition,
    )

    progress_events, progress_writer = progress_capture
    summary = mock.Mock()
    observe = partial(
        report_transition,
        AdmissionProgress(
            "probe",
            1.0,
            presenter=ProgressPresenter(progress_writer, progress_events.render),
        ),
    )

    def fail_during_observation() -> None:
        """Check the active handlers before propagating the simulated failure."""
        with observe_progress(observe, summary.interrupted):
            assert all(
                signal.getsignal(number) is known_handler for number in SIGNALS
            ), "lifecycle reporting does not install process signal handlers"
            raise error

    with pytest.raises(error):
        fail_during_observation()
    assert progress_writer.wait(5), "terminal renderer callback completed"
    assert [event.stage for event in progress_events] == [stage], "one terminal event"
    assert all(signal.getsignal(number) is known_handler for number in SIGNALS), (
        "handlers restored"
    )
    if stage == "cancelled":
        summary.interrupted.assert_called_once_with()
    else:
        summary.interrupted.assert_not_called()


@pytest.mark.parametrize("keyboard", [False, True], ids=["signal", "keyboard"])
def test_adapter_run_installs_signal_observation_at_its_boundary(
    monkeypatch: pytest.MonkeyPatch, metric_sink, progress_events, *, keyboard: bool
) -> None:
    """Only a fatal signal finalizes before the signal context unwinds."""
    from unittest import mock

    from buildlimits import adapter
    from buildlimits.heartbeat_writer import ProgressWriter
    from buildlimits.metrics import Metrics
    from buildlimits.protocol import Exit

    callbacks = []
    before_finalization = []

    @contextlib.contextmanager
    def observe(interrupted: cabc.Callable[[], None]) -> cabc.Generator[None]:
        """Capture the summary before control returns to the adapter."""
        callbacks.append(interrupted)
        try:
            yield
        finally:
            if not keyboard:
                interrupted()
            before_finalization.extend(metric_sink.records)

    retry = mock.Mock(return_value=Exit(code=0))
    reproduce = mock.Mock(return_value=0)
    monkeypatch.setattr(adapter, "observe_signals", observe)
    monkeypatch.setattr(adapter, "_retry_request", retry)
    monkeypatch.setattr(adapter, "_reproduce", reproduce)
    invocation = adapter.Invocation(
        ["rustc"],
        cacheable=True,
        writer=ProgressWriter(None),
        renderer=progress_events.render,
    )
    metrics = Metrics(metric_sink, source="adapter")
    if keyboard:
        retry.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            adapter.run(invocation, metrics=metrics)
        assert not before_finalization, "keyboard unwinding defers finalization"
        reproduce.assert_not_called()
    else:
        assert adapter.run(invocation, metrics=metrics) == 0, (
            "return the compiler status"
        )
        reproduce.assert_called_once()
        assert len(before_finalization) == 1, "summary precedes reproduction"
    retry.assert_called_once()
    assert len(callbacks) == 1, "install one callback per invocation"
    assert len(metric_sink.records) == 1, "emit one summary"
    assert metric_sink.records[0]["BUILD_LIMITS_OUTCOME"] == "interrupted", (
        "both interruption paths report cancellation"
    )


def test_signal_during_writer_start_reproduces_without_rendering() -> None:
    """Fatal cancellation must not re-enter the writer lock through a renderer."""
    import subprocess
    import sys

    program = """
import os
import signal
import sys
from unittest.mock import patch
from buildlimits import adapter
from buildlimits.heartbeat_writer import ProgressWriter

def interrupt(thread):
    assert writer._lock.locked()
    os.kill(os.getpid(), signal.SIGTERM)

def render(event):
    print(event.stage, flush=True)
    return "non-silent " + event.stage

writer = ProgressWriter(sys.stderr, thread_starter=interrupt)
invocation = adapter.Invocation(["rustc"], cacheable=False, writer=writer, renderer=render)
with patch.object(adapter, "_retry_request", side_effect=lambda *_: writer.report("first")):
    adapter.run(invocation)
"""
    result = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, check=False, timeout=5
    )
    assert result.returncode == -signal.SIGTERM, result.stderr
    assert result.stdout == b"", "signal handling cannot call an arbitrary renderer"
    assert result.stderr == b"", "no progress line was submitted before the signal"
