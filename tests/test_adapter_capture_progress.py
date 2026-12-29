"""Declared admission failures retain progress and terminal accounting boundaries."""

import typing as typ

import pytest
from test_adapter_metrics import _connected_adapter

from buildlimits import adapter
from buildlimits.attributes import AttributeCaptureError
from buildlimits.framing import ProtocolError
from buildlimits.heartbeat_writer import ProgressWriter
from buildlimits.metrics import Metrics

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from conftest import RecordingSink

    from buildlimits.adapter_progress import ProgressEvent
    from buildlimits.metrics import Priority


@pytest.mark.parametrize(
    "error",
    [
        adapter.AdapterError("admission failed"),
        AttributeCaptureError("umask unavailable"),
        ProtocolError("frame rejected"),
        OSError("capture unavailable"),
    ],
    ids=["admission", "attribute-capture", "protocol", "operating-system"],
)
def test_run_observes_each_declared_failure_before_finalization(
    monkeypatch: pytest.MonkeyPatch, metric_sink: RecordingSink, error: Exception
) -> None:
    """Capture failures offer one failed event and preserve the original exception."""
    client, server = _connected_adapter(monkeypatch)
    writer = ProgressWriter(None)
    diagnostic = adapter.FailureDiagnostic()
    events = []
    original_emit = metric_sink.emit

    def render(event: ProgressEvent) -> None:
        """Observe the event without requesting an output line."""
        events.append(event.stage)

    def capture() -> typ.NoReturn:
        """Fail at the real request-attribute boundary."""
        raise error

    def emit(record: cabc.Mapping[str, str], *, priority: Priority) -> bool:
        """Verify terminal offering precedes the final admission record."""
        assert diagnostic.reported, "terminal diagnostic offered before summary"
        return original_emit(record, priority=priority)

    monkeypatch.setattr(adapter.attributes, "capture", capture)
    monkeypatch.setattr(metric_sink, "emit", emit)
    with client, server, pytest.raises(type(error)) as raised:
        adapter.run(
            adapter.Invocation(["rustc"], cacheable=False),
            observation=adapter.RunObservation(
                presentation=adapter.Presentation(writer=writer, renderer=render),
                failure_diagnostic=diagnostic,
            ),
            metrics=Metrics(metric_sink, source="adapter"),
        )
    assert writer.wait(5), "accepted callbacks completed before inspection"
    assert raised.value is error, "propagate the exact original failure"
    assert events.count("failed") == 1, "offer one terminal failed observation"
    assert len(metric_sink.records) == 1, "finalize the admission exactly once"
