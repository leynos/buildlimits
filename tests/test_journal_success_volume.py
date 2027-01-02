"""Measure records and bytes before and after on one replayed workload.

The workload is a tenth of a 20-minute sample from a busy build host, as issue
189 records it: 342 compiles in 120 seconds, 259 clean store appends and 116
quiet-point decisions. Bytes are those of the fields each record sends; the
journal adds its own metadata to every entry on top, so the saving per record
on disk is larger.
"""

import json
import socket
import types
import typing as typ

from groups_helpers import FakeGroups
from pool_helpers import attach_pool
from request_helpers import crate_pending

from buildlimits.admission import Group
from buildlimits.config import SupervisorConfig
from buildlimits.journal_success import JournalPolicy
from buildlimits.metrics import Metrics
from buildlimits.outcome_ports import StoreResult
from buildlimits.outcome_telemetry import OutcomeTelemetry
from buildlimits.supervisor import Supervisor, SupervisorTelemetry
from buildlimits.tracing import JournalTracer

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    import pytest

    from buildlimits.groups import Groups
    from buildlimits.journal_native import JournalSink

COMPILES, APPENDS, DECISIONS, SECONDS = 342, 259, 116, 120


class _CountingSink:
    """Total the records and field bytes of metrics and spans alike."""

    def __init__(self) -> None:
        """Start empty."""
        self.records = 0
        self.size = 0

    def emit(self, record: cabc.Mapping[str, str], **_options: object) -> bool:
        """Count one record."""
        self.records += 1
        self.size += len(json.dumps(dict(record)))
        return True

    emit_trace = emit


def _replay(mode: str, monkeypatch: pytest.MonkeyPatch) -> _CountingSink:
    """Run the workload through a real supervisor's emitters."""
    now = [0.0]
    sink = _CountingSink()
    supervisor = Supervisor(
        SupervisorConfig(journal_success_records=mode),
        clock=lambda: now[0],
        telemetry=SupervisorTelemetry(metrics=Metrics(sink)),
    )
    supervisor.tracer = JournalTracer("supervisor", typ.cast("JournalSink", sink))
    supervisor.groups = typ.cast(
        "Groups",
        FakeGroups(order=[], placed=types.SimpleNamespace(exec_error=None)),
    )
    telemetry = OutcomeTelemetry(
        supervisor.metrics, supervisor.tracer, policy=JournalPolicy.from_setting(mode)
    )
    attach_pool(supervisor)
    client, connection = socket.socketpair()
    with supervisor.selector, client, connection:
        monkeypatch.setattr(supervisor.requests, "notify", lambda *_args: None)
        for index in range(1, COMPILES + 1):
            now[0] = index * SECONDS / COMPILES
            entry = crate_pending(index)
            entry.conn = connection
            supervisor.requests.pending[index] = entry
            supervisor.admission.groups[f"g{index}"] = Group(
                f"g{index}", index, b"a", cached=False
            )
            supervisor._launch(index, f"g{index}", cached=False)
            # The two per-request records this change leaves alone.
            supervisor.metrics.emit(
                "request_finished",
                outcome="completed",
                reason="none",
                cancellation="none",
                priority_class="ordinary",
                wait_seconds=0.0,
                runtime_seconds=1.5,
            )
            supervisor.metrics.emit(
                "cache_outcome",
                cache_result="miss",
                outcome_attribution="solo",
                crate_origin="registry",
                outcome_reason="none",
                runtime_seconds=1.5,
                window_groups=1,
                record_omitted="none",
            )
            if index <= APPENDS:
                telemetry.store_result(StoreResult("append", "none", 1, 0))
            if index <= DECISIONS:
                telemetry.selection(is_quiet=False)
            telemetry.flush(now[0])
            supervisor.gauges.sample(now[0])
            supervisor.gauges.publish(now[0])
        telemetry.flush(now[0], force=True)
        supervisor.gauges.publish(now[0], force=True)
    return sink


def test_summaries_remove_most_of_the_three_success_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Record the before and after figures for the replayed workload."""
    before, after = _replay("each", monkeypatch), _replay("summary", monkeypatch)
    removed = before.records - after.records
    print(
        f"each: {before.records} records, {before.size} bytes; "
        f"summary: {after.records} records, {after.size} bytes"
    )
    assert removed >= COMPILES + APPENDS + DECISIONS - 10, (
        "only a handful of period summaries replace the individual records"
    )
    assert after.size < before.size * 0.75, "at least a quarter fewer field bytes"
