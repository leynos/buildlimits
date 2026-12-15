"""Gating requests are recorded, split by class, and shown in status (#109).

Recording is observation: none of these readings may change admission.
"""

import typing as typ

import pytest
from journal_fixtures import journal_lines, journal_runner
from request_helpers import launch_pending
from supervisor_helpers import supervisor

from buildlimits import effect_dispatch, metrics_report, requester_metrics, status
from buildlimits.admission_selection import Priority
from buildlimits.metrics import VOCABULARIES
from buildlimits.metrics_query import query
from buildlimits.priority_class import PriorityClass
from buildlimits.status_render import render

if typ.TYPE_CHECKING:
    from conftest import RecordingSink

    from buildlimits.metrics import Metrics
    from buildlimits.supervisor import Supervisor

__all__ = ["supervisor"]  # Re-exported so pytest finds the fixture here.

PROC_MACRO = ("rustc", "--crate-type", "proc-macro", "lib.rs")
LIBRARY = ("rustc", "--crate-type=lib", "lib.rs")


def test_the_vocabulary_carries_exactly_the_two_class_tokens() -> None:
    """The journal field is a closed token set, so it holds no identifier."""
    assert VOCABULARIES["priority_class"] == {"gating", "ordinary"}, (
        "the metric tokens are the class values"
    )


@pytest.mark.parametrize(
    ("argv", "expected"),
    [(PROC_MACRO, PriorityClass.GATING), (LIBRARY, PriorityClass.ORDINARY)],
)
def test_a_recorded_request_knows_its_class(
    argv: tuple[str, ...], expected: PriorityClass
) -> None:
    """The class is derived when the request is recorded, from its own flags."""
    pending = launch_pending(argv)

    assert pending.priority_class is expected, "the class follows the flags"
    assert pending.is_gating == (expected is PriorityClass.GATING), "and the flag"


def test_the_finished_fields_carry_the_class() -> None:
    """A finished request reports its class beside its wait."""
    pending = launch_pending(PROC_MACRO)

    fields = requester_metrics.finished_fields(pending, 3.0, outcome="completed")

    assert fields["priority_class"] == "gating", "the class is a bounded token"


def test_the_admitted_event_carries_the_class(
    supervisor: Supervisor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``request_admitted`` names the class of the request it admitted."""
    emitted: list[dict[str, object]] = []
    monkeypatch.setattr(
        supervisor.metrics,
        "emit",
        lambda event, **fields: emitted.append({"event": event, **fields}),
    )
    pending = launch_pending(PROC_MACRO)

    effect_dispatch.record_admitted(supervisor, pending, cached=False)

    assert emitted[0]["event"] == "request_admitted", "the event is an admission"
    assert emitted[0]["priority_class"] == "gating", "the admission is attributed"


def _recorded_report(sink: RecordingSink) -> dict[str, object]:
    """Read the recorded events through the metrics command's query and report.

    Returns
    -------
    dict[str, object]
        The report for all events accepted by the recording sink.
    """
    lines = journal_lines((row, at) for at, row in enumerate(sink.records))
    window = query(runner=journal_runner(lines))
    assert len(window.records) == len(sink.records), "all events survived decoding"
    return metrics_report.report(window)


def test_the_report_splits_waits_by_class(
    metrics: Metrics, metric_sink: RecordingSink
) -> None:
    """Percentiles are reported per class, only when classes were recorded."""
    for wait, kind in ((1.0, "gating"), (9.0, "ordinary"), (11.0, "ordinary")):
        assert metrics.emit(
            "request_finished",
            wait_seconds=wait,
            priority_class=kind,
            outcome="completed",
        ), "the supervisor emitted the classified request"

    section = _recorded_report(metric_sink)

    priority = typ.cast("dict[str, dict[str, object]]", section["priority"])
    assert priority["finished"] == {"gating": 1, "ordinary": 2}, "counts by class"
    waits = typ.cast("dict[str, dict[str, object]]", priority["wait_seconds"])
    assert waits["gating"]["p50"] == pytest.approx(1.0), "the gating median"
    assert waits["ordinary"]["p50"] == pytest.approx(9.0), "the ordinary median"


def test_a_window_without_classes_has_no_priority_section(
    metrics: Metrics, metric_sink: RecordingSink
) -> None:
    """Records from before this change leave the report unchanged."""
    assert metrics.emit("request_finished", wait_seconds=1.0, outcome="completed"), (
        "the supervisor emitted a legacy request"
    )
    assert "priority" not in _recorded_report(metric_sink), "no class, no section"


def test_status_counts_waiting_requests_by_class(supervisor: Supervisor) -> None:
    """The status document splits the queue and marks each waiting request."""
    admission = supervisor.admission
    admission.priority = Priority(max_bypass=2)
    for request_id, argv in ((1, LIBRARY), (2, PROC_MACRO), (3, LIBRARY)):
        pending = launch_pending(argv)
        pending.request_id = request_id
        supervisor.requests.pending[request_id] = pending
        admission.submit(request_id, preferred=pending.is_gating)

    document = status.describe(supervisor)

    section = typ.cast("dict[str, object]", document["admission"])
    assert (section["queued_gating"], section["queued_ordinary"]) == (1, 2), (
        "the queue is split by class"
    )
    queued = typ.cast("list[dict[str, object]]", document["queued"])
    assert [entry["priority"] for entry in queued] == [
        "ordinary",
        "gating",
        "ordinary",
    ], "each waiting request carries its class, in queue order"
    waiting = [
        line for line in render(document).splitlines() if line.startswith("waiting ")
    ]
    markers = [line.endswith(" (gating)") for line in waiting]
    assert markers == [False, True, False], (
        "only the waiting proc-macro has a gating marker"
    )
