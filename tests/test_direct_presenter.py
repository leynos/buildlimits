"""Direct callbacks retain the same bounded isolation as composed callbacks."""

from pathlib import Path
from threading import Event, Thread
from unittest import mock

import pytest
from progress_test_helpers import RecordingWriter

from buildlimits.adapter_observation import ProgressPresenter
from buildlimits.adapter_progress import ProgressEvent
from buildlimits.heartbeat_writer import ProgressWriter
from buildlimits.progress_loss import LossCause


def test_direct_raising_callback_is_isolated() -> None:
    """A completed failed renderer remains a fixed diagnostic loss."""

    def fail(_event: ProgressEvent) -> None:
        """Refuse presentation without changing the observation caller."""
        raise LookupError("renderer")

    writer = ProgressWriter(None)
    presenter = ProgressPresenter(writer, renderer=fail)
    presenter.present(ProgressEvent("active", "demo", 1))
    assert writer.wait(5), "worker callback finished"
    assert writer.loss_summary.dominant_cause is LossCause.RENDER_EXCEPTION, (
        "fixed failure cause"
    )


def test_direct_stalled_callback_does_not_hold_caller() -> None:
    """A supplied formatter cannot block a direct present call."""
    entered, release, returned = Event(), Event(), Event()

    def stall(_event: ProgressEvent) -> None:
        """Hold the callback until the main test releases it."""
        entered.set()
        release.wait(5)

    writer = ProgressWriter(None)
    presenter = ProgressPresenter(writer, renderer=stall)

    def call() -> None:
        """Expose direct-call completion independently of renderer completion."""
        presenter.present(ProgressEvent("active", "demo", 1))
        returned.set()

    caller = Thread(target=call)
    caller.start()
    try:
        assert entered.wait(2), "formatter entered"
        assert returned.wait(0.5), "present returned while the formatter stayed blocked"
    finally:
        release.set()
        caller.join(5)
        writer.wait(5)


def test_direct_callbacks_observe_distinct_refusals(tmp_path: Path) -> None:
    """Two accepted observations produce only one human-readable notice."""
    seen = []

    def render(event: ProgressEvent) -> str:
        """Observe each accepted callback with one fixed display line."""
        seen.append(event)
        return "busy"

    with (tmp_path / "output").open("w+") as stream:
        writer = ProgressWriter(stream)
        presenter = ProgressPresenter(writer, renderer=render)
        for seconds in (1, 2):
            presenter.present(ProgressEvent("busy", "demo", seconds), notice=True)
            assert writer.wait(5), "accepted callback completed before next refusal"
        assert [event.seconds for event in seen] == [1, 2], (
            "both refusals are observable"
        )
        stream.seek(0)
        assert stream.read() == "busy\n", "display deduplicates accepted notices"
        assert writer.dropped == 0, "drained callbacks have no known loss"


def test_default_presenter_keeps_caller_formatting() -> None:
    """Built-in formatting still offers already-rendered text synchronously."""
    writer = RecordingWriter()
    presenter = ProgressPresenter(writer)
    presenter.present(ProgressEvent("active", "demo", 1))
    assert writer.lines == ["[rustc-heartbeat] demo: still compiling after 1s"], (
        "default text is offered synchronously"
    )


def test_custom_renderer_cannot_select_caller_execution() -> None:
    """A supplied callback must stay isolated even with an explicit policy."""
    from buildlimits.adapter_observation import RendererExecution

    renderer = mock.Mock(side_effect=AssertionError("caller callback ran"))

    with pytest.raises(ValueError, match="custom renderer requires worker execution"):
        ProgressPresenter(renderer=renderer, execution=RendererExecution.CALLER)
    renderer.assert_not_called()
