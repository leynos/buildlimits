"""Count progress lines the adapter could not deliver to stderr."""

import collections.abc as cabc
import dataclasses
import io
import socket
import sys
import typing as typ
from functools import partial
from threading import Event, Thread
from unittest import mock

import pytest
from test_adapter_metrics import _connected_adapter
from test_adapter_progress import _blocked_writer

from buildlimits import adapter, adapter_metrics
from buildlimits.heartbeat_writer import (
    Delivery,
    ProgressWriter,
)
from buildlimits.metrics import Metrics
from buildlimits.metrics_schema import VOCABULARIES
from buildlimits.progress_loss import LossCause, LossLedger, LossSummary
from buildlimits.protocol import Admitted, Exit, Finished, Reply, encode_reply
from buildlimits.timing import Clock, RetryWait

if typ.TYPE_CHECKING:
    from conftest import RecordingSink


def _short_write(_fd: int, payload: bytes) -> int:
    """Model a stream that accepts all but one offered byte."""
    return len(payload) - 1


def test_loss_summary_is_immutable_and_uses_declaration_order_for_ties() -> None:
    """Loss snapshots stay stable and select one fixed dominant cause."""
    ledger = LossLedger()
    initial = ledger.summary
    ledger.record(LossCause.SHORT_WRITE)
    ledger.record(LossCause.WRITE_EXCEPTION)
    tied = ledger.summary
    ledger.record(LossCause.SHORT_WRITE)

    assert initial == LossSummary(0, None), "the initial snapshot is empty"
    assert tied == LossSummary(2, LossCause.WRITE_EXCEPTION), (
        "declaration order breaks equal-count ties"
    )
    assert ledger.summary == LossSummary(3, LossCause.SHORT_WRITE), (
        "the leading cause follows observed counts"
    )
    assert not hasattr(tied, "__dict__"), "the snapshot is slotted"
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(tied, dataclasses.fields(tied)[0].name, 0)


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
        assert record["BUILD_LIMITS_PROGRESS_LOSS_CAUSE"] == cause.name.lower(), (
            "the summary reports the fixed dominant cause"
        )
    else:
        assert "BUILD_LIMITS_PROGRESS_LOSS_CAUSE" not in record, (
            "zero losses omit a cause"
        )


def test_adapter_finished_reports_pulse_busy_loss(
    monkeypatch: pytest.MonkeyPatch,
    metric_sink: RecordingSink,
    connected_sockets: tuple[socket.socket, socket.socket],
    tmp_path,
) -> None:
    """The adapter summary identifies a pulse rejected by a held writer."""
    now = [0.0]
    replies = iter((Admitted("g", False), Finished(Exit(code=0))))

    def next_reply(
        _conn: socket.socket,
        _heartbeat: adapter.AdmissionProgress,
        **_kwargs: object,
    ) -> Reply | None:
        """Advance across each wait boundary so both pulse phases become due."""
        assert _conn is connected_sockets[0], "adapter uses the connected socket"
        now[0] += 0.2
        return next(replies)

    monkeypatch.setattr(adapter, "heartbeat_seconds", lambda _env: 0.1)
    monkeypatch.setattr(adapter, "_next_reply", next_reply)
    retry = RetryWait(
        Clock(lambda: now[0], lambda _seconds: None),
        lambda _low, high: high,
    )
    with _blocked_writer(tmp_path, first_line="held pulse", fails=False) as (
        writer,
        _release,
        _calls,
    ):
        result = adapter.run(
            adapter.Invocation(["rustc"], cacheable=True, writer=writer),
            retry=retry,
            metrics=Metrics(metric_sink, source="adapter"),
        )

    assert result == 0, "the compiler result passes through"
    record = metric_sink.records[0]
    assert int(record["BUILD_LIMITS_PROGRESS_DROPPED"]) >= 1, (
        "a pulse rejected while the writer is occupied is counted"
    )
    assert record["BUILD_LIMITS_PROGRESS_LOSS_CAUSE"] == "pulse_busy", (
        "the summary preserves the fixed pulse-busy cause"
    )


def _send_success(server: socket.socket) -> None:
    """Complete an admission without adding any supervisor notices."""
    server.sendall(encode_reply(Admitted("g", False)))
    server.sendall(encode_reply(Finished(Exit(code=0))))


def test_adapter_finished_reports_notice_queue_full_loss(
    metric_sink: RecordingSink,
    connected_sockets: tuple[socket.socket, socket.socket],
    tmp_path,
) -> None:
    """A refused notice beyond the bounded queue is named in the summary."""
    _send_success(connected_sockets[1])
    with _blocked_writer(tmp_path, first_line="held pulse", fails=False) as (
        writer,
        _release,
        _calls,
    ):
        for notice_number in range(3):
            assert writer.report(f"pending notice {notice_number}", notice=True) is (
                Delivery.ACCEPTED
            ), "the three pending notice slots accept one notice each"
        assert writer.report("refusal notice", notice=True) is Delivery.DROPPED, (
            "the refusal notice exceeds the bounded queue"
        )
        assert _run_adapter_with_writer(writer, metric_sink) == 0, (
            "the compiler result passes through"
        )

    record = metric_sink.records[0]
    assert record["BUILD_LIMITS_PROGRESS_LOSS_CAUSE"] == "notice_queue_full", (
        "the summary identifies the refused notice category"
    )
    assert writer.loss_summary.dominant_cause is LossCause.NOTICE_QUEUE_FULL, (
        "the loss port keeps the same fixed cause"
    )


def test_offer_failure_is_counted_by_the_public_report_path() -> None:
    """An exceptional offer is mapped to one bounded public loss category."""
    ledger = LossLedger()
    writer = ProgressWriter(io.StringIO(), losses=ledger)
    with mock.patch.object(writer, "_offer", side_effect=RuntimeError("offer failed")):
        assert writer.report("a diagnostic") is Delivery.DROPPED, (
            "the public report call exposes the failed offer"
        )
    assert ledger.summary == LossSummary(1, LossCause.OFFER_FAILURE), (
        "the exception detail is replaced by a fixed loss category"
    )


def test_progress_loss_cause_uses_the_schema_vocabulary(
    metric_sink: RecordingSink,
) -> None:
    """Metrics reject untrusted progress labels outside fixed categories."""
    assert VOCABULARIES["progress_loss_cause"] == frozenset(
        cause.name.lower() for cause in LossCause
    ), "all writer causes have a schema-owned token"
    metrics = Metrics(metric_sink, source="adapter")
    metrics.emit("adapter_finished", progress_loss_cause="/private/path")

    assert "BUILD_LIMITS_PROGRESS_LOSS_CAUSE" not in metric_sink.records[0], (
        "untrusted labels never reach the journal"
    )
    assert metrics.dropped_fields == 1, "the invalid field is counted"


def test_interrupted_summary_reads_loss_snapshot_without_waiting_for_writer_lock(
    metric_sink: RecordingSink,
) -> None:
    """Fatal signal metrics do not wait for a loss update already holding lock."""
    ledger = LossLedger()
    writer = ProgressWriter(None, losses=ledger)
    writer.report("rejected")
    summary = adapter_metrics.AdapterMetrics(
        lambda: 1.0,
        0.0,
        Metrics(metric_sink, source="adapter"),
        progress_loss=lambda: writer.loss_summary,
    )
    finished = Event()
    worker = Thread(target=lambda: (summary.interrupted_by_signal(), finished.set()))
    with ledger._lock:
        worker.start()
        completed_while_locked = finished.wait(1.0)
    worker.join(timeout=5.0)

    assert completed_while_locked, "summary reads the immutable snapshot directly"
    assert not worker.is_alive(), "the finalizer thread exits"
    record = metric_sink.records[0]
    assert record["BUILD_LIMITS_PROGRESS_DROPPED"] == "1", "total is preserved"
    assert record["BUILD_LIMITS_PROGRESS_LOSS_CAUSE"] == "no_stream", (
        "the cause comes from the same immutable snapshot"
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
    _send_success(connected_sockets[1])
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


def test_terminal_timeout_precedes_cli_summary(
    monkeypatch: pytest.MonkeyPatch, metric_sink: RecordingSink
) -> None:
    """An exhausted terminal budget is counted before CLI error finalization."""
    writer = ProgressWriter(sys.stderr)
    wait = mock.Mock(return_value=False)
    monkeypatch.setattr(writer, "wait", wait)
    monkeypatch.setattr(adapter, "ProgressWriter", lambda _: writer)
    monkeypatch.setattr(adapter, "in_admitted_scope", lambda _: False)
    monkeypatch.setattr(adapter_metrics, "JournalSink", lambda **_: metric_sink)
    monkeypatch.setattr(
        adapter, "_retry_request", mock.Mock(side_effect=OSError("private path"))
    )
    status = adapter._main(["rustc"], cacheable=False)
    assert status == adapter.FAILURE_STATUS, "retain the adapter error status"
    wait.assert_called_once_with(0.05)
    assert len(metric_sink.records) == 1, "emit a single admission summary"
    record = metric_sink.records[0]
    assert record["BUILD_LIMITS_PROGRESS_DROPPED"] == "1", "count the missed line"
    assert record["BUILD_LIMITS_PROGRESS_LOSS_CAUSE"] == "diagnostic_budget", (
        "only a fixed cause may reach the journal"
    )
