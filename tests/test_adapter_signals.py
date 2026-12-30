"""Exercise adapter_signals within one compiler invocation.

The lifecycle observer supplies summary callbacks while these handlers restore
caller dispositions and reproduce fatal signals without invoking presentation.
"""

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
    tmp_path, *, keyboard: bool
) -> None:
    """Real interruption emits its summary before the subprocess exits."""
    import json
    import subprocess
    import sys

    destination = tmp_path / "summary.json"
    program = """
import json
import os
import signal
import sys
from pathlib import Path
from unittest.mock import patch
from buildlimits import adapter
from buildlimits.metrics import Metrics
class Sink:
    def emit(self, record, **options):
        Path(sys.argv[1]).write_text(json.dumps(dict(record)))
def connect(*args):
    if sys.argv[2] == "keyboard":
        raise KeyboardInterrupt
    os.kill(os.getpid(), signal.SIGTERM)
with patch.object(adapter, "connect", connect):
    adapter.run(adapter.Invocation(["rustc"], cacheable=False),
                metrics=Metrics(Sink(), source="adapter"))
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            program,
            str(destination),
            "keyboard" if keyboard else "signal",
        ],
        capture_output=True,
        check=False,
        timeout=5,
    )
    assert result.returncode == (-signal.SIGINT if keyboard else -signal.SIGTERM), (
        "the interruption is reproduced by the subprocess"
    )
    record = json.loads(destination.read_text())
    assert record["BUILD_LIMITS_OUTCOME"] == "interrupted", "summary survives exit"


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
    # The injected starter runs synchronously during writer startup.
    os.kill(os.getpid(), signal.SIGTERM)

def render(event):
    print(event.stage, flush=True)
    return "non-silent " + event.stage

writer = ProgressWriter(sys.stderr, thread_starter=interrupt)
invocation = adapter.Invocation(["rustc"], cacheable=False)
presentation = adapter.Presentation(writer=writer, renderer=render)
with patch.object(adapter, "connect", side_effect=lambda *_: writer.report("first")):
    adapter.run(invocation, observation=adapter.RunObservation(presentation))
"""
    result = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, check=False, timeout=5
    )
    assert result.returncode == -signal.SIGTERM, result.stderr
    assert result.stdout == b"", "signal handling cannot call an arbitrary renderer"
    assert result.stderr == b"", "no progress line was submitted before the signal"
