"""Count progress lines the adapter could not deliver to stderr."""

import collections.abc as cabc
import socket
import sys
import typing as typ
from functools import partial
from unittest import mock

import pytest
from test_adapter_metrics import _connected_adapter

from buildlimits import adapter, adapter_metrics
from buildlimits.heartbeat_writer import LossCause, ProgressWriter
from buildlimits.metrics import Metrics
from buildlimits.protocol import Admitted, Exit, Finished, Reply, encode_reply

if typ.TYPE_CHECKING:
    from conftest import RecordingSink


def _short_write(_fd: int, payload: bytes) -> int:
    """Model a stream that accepts all but one offered byte."""
    return len(payload) - 1


def _run_adapter_with_writer(writer: ProgressWriter, metric_sink: RecordingSink) -> int:
    """Use the production adapter path with an injected progress writer."""
    return adapter.run(
        adapter.Invocation(["rustc"], cacheable=True, writer=writer),
        metrics=Metrics(metric_sink, source="adapter"),
    )


@pytest.fixture
def connected_sockets(
    monkeypatch: pytest.MonkeyPatch,
) -> cabc.Iterator[tuple[socket.socket, socket.socket]]:
    """Reuse the adapter metrics setup and close both sockets after each test."""
    connections = _connected_adapter(monkeypatch)
    yield connections
    for connection in connections:
        connection.close()


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            (
                partial(ProgressWriter, None),
                "cache unavailable",
                "1",
                LossCause.NO_STREAM,
            ),
            id="stream-absent",
        ),
        pytest.param(
            (
                partial(
                    ProgressWriter,
                    sys.stderr,
                    write=mock.Mock(side_effect=OSError("closed stderr")),
                ),
                "cache unavailable",
                "1",
                LossCause.WRITE_EXCEPTION,
            ),
            id="write-error",
        ),
        pytest.param(
            (
                partial(ProgressWriter, sys.stderr, write=_short_write),
                "cache unavailable",
                "1",
                LossCause.SHORT_WRITE,
            ),
            id="short-write",
        ),
        pytest.param((partial(ProgressWriter, None), "", "0", None), id="silent-stage"),
    ],
)
def test_adapter_finished_counts_progress_delivery_loss(
    monkeypatch: pytest.MonkeyPatch,
    metric_sink: RecordingSink,
    connected_sockets: tuple[socket.socket, socket.socket],
    case: tuple[cabc.Callable[[], ProgressWriter], str, str, LossCause | None],
) -> None:
    """Final summaries count undelivered lines and omit silent transitions."""
    writer_factory, notice, expected, cause = case
    _, server = connected_sockets
    progress_writer = writer_factory()
    progress_writer.report(None)
    server.sendall(encode_reply(Admitted("g", False, notice)))
    server.sendall(encode_reply(Finished(Exit(code=0))))
    next_reply = adapter._next_reply

    def wait_for_write_before_result(
        conn: socket.socket,
        heartbeat: adapter.AdmissionProgress,
        deadline: float | None = None,
    ) -> Reply | None:
        """Observe write completion before the adapter finalizes its summary."""
        reply = next_reply(conn, heartbeat, deadline=deadline)
        assert progress_writer.wait(5), "progress write completed before summary"
        return reply

    monkeypatch.setattr(adapter, "_next_reply", wait_for_write_before_result)
    assert _run_adapter_with_writer(progress_writer, metric_sink) == 0, (
        "the compiler result passes through"
    )
    record = metric_sink.records[0]
    assert record["BUILD_LIMITS_PROGRESS_DROPPED"] == expected, (
        "the summary counts only progress lines that were not delivered"
    )
    assert progress_writer.dropped == int(expected), "the writer exposes its drop count"
    if cause is not None:
        assert progress_writer.losses[cause] == int(expected), (
            "the writer exposes the bounded reason for the loss"
        )


def test_interrupted_adapter_summary_counts_rejected_progress(
    monkeypatch: pytest.MonkeyPatch,
    metric_sink: RecordingSink,
    connected_sockets: tuple[socket.socket, socket.socket],
) -> None:
    """Interruption finalization includes drops already observed by its writer."""
    _, server = connected_sockets
    server.sendall(encode_reply(Admitted("g", False, "cache unavailable")))
    progress_writer = ProgressWriter(None)
    next_reply = adapter._next_reply
    calls = 0

    def interrupt_after_admission(
        conn: socket.socket,
        heartbeat: adapter.AdmissionProgress,
        deadline: float | None = None,
    ) -> Reply | None:
        """Interrupt after the admitted notice has been processed."""
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt
        return next_reply(conn, heartbeat, deadline=deadline)

    monkeypatch.setattr(adapter, "_next_reply", interrupt_after_admission)
    with pytest.raises(KeyboardInterrupt):
        _run_adapter_with_writer(progress_writer, metric_sink)
    record = metric_sink.records[0]
    assert record["BUILD_LIMITS_OUTCOME"] == "interrupted", "outcome is retained"
    assert record["BUILD_LIMITS_PROGRESS_DROPPED"] == "1", (
        "interrupted finalization includes the rejected notice"
    )


def test_adapter_finished_caps_progress_drops(
    monkeypatch: pytest.MonkeyPatch,
    metric_sink: RecordingSink,
    connected_sockets: tuple[socket.socket, socket.socket],
) -> None:
    """The summary bounds dropped-line counts with the shared counter ceiling."""
    monkeypatch.setattr(adapter_metrics, "MAX_COUNTER", 2)
    _, server = connected_sockets
    server.sendall(encode_reply(Admitted("g", False)))
    server.sendall(encode_reply(Finished(Exit(code=0))))
    progress_writer = ProgressWriter(None)
    for _ in range(3):
        progress_writer.report("deliberately rejected line")
    assert _run_adapter_with_writer(progress_writer, metric_sink) == 0, (
        "the compiler result passes through"
    )
    assert metric_sink.records[0]["BUILD_LIMITS_PROGRESS_DROPPED"] == "2", (
        "the summary saturates the drop count"
    )
    assert progress_writer.dropped == 3, "the writer retains the observed loss count"
