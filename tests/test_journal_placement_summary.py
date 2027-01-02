"""Which scope placements are counted on ``gauges`` and which keep their span."""

import socket
import types
import typing as typ

import pytest
from conftest import RecordingSink, RefusingSink
from groups_helpers import FakeGroups, admit_group

from buildlimits.config import SupervisorConfig
from buildlimits.metrics import MAX_COUNTER, Metrics
from buildlimits.metrics_gauges import GaugeAccumulator
from buildlimits.metrics_pressure import GaugePublisher
from buildlimits.summary_totals import RankEvent, SummaryTotals
from buildlimits.supervisor import Supervisor, SupervisorTelemetry

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.requesters import Pending
    from buildlimits.tracing import JournalTracer


class _Span:
    """Record how a placement span ended, if it did."""

    def __init__(self) -> None:
        """Start unfinished."""
        self.finished: list[str] = []
        self.stop_modes: list[object] = []

    def finish(self, *, outcome: str, **fields: object) -> None:
        """Keep the terminal outcome and the stop it happened under."""
        self.finished.append(outcome)
        self.stop_modes.append(fields.get("stop_mode"))


def _launch(  # pylint: disable=too-many-arguments  # one keyword per condition.
    mode: str,
    *,
    seconds: float = 0.0,
    connected: bool = True,
    traced: bool = True,
    stop: cabc.Callable[[Supervisor], object] | None = None,
    span: _Span | None = None,
) -> tuple[list[str], int]:
    """Place one group, taking ``seconds`` on the supervisor's clock."""
    now = [0.0]
    sink = RecordingSink()
    supervisor = Supervisor(
        SupervisorConfig(journal_success_records=mode),
        clock=lambda: now[0],
        telemetry=SupervisorTelemetry(metrics=Metrics(sink)),
    )
    span = span or _Span()
    supervisor.tracer = typ.cast(
        "JournalTracer",
        types.SimpleNamespace(start=lambda _name: span if traced else None),
    )

    class _SlowGroups(FakeGroups):
        """Advance the clock while placing."""

        def place(
            self, entry: Pending, group_id: str, *, cached: bool
        ) -> object | None:
            """Take the configured time, then place."""
            now[0] += seconds
            return FakeGroups.place(self, entry, group_id, cached=cached)

    groups = _SlowGroups(order=[], placed=types.SimpleNamespace(exec_error=None))
    admit_group(supervisor, groups)
    client, connection = socket.socketpair()
    with supervisor.selector, client, connection:
        if stop is not None:
            stop(supervisor)
        if connected:
            supervisor.requests.pending[1].conn = connection
        supervisor._launch(1, "g1", cached=False)
        supervisor.gauges.sample(now[0])
        supervisor.gauges.publish(now[0], force=True)
    gauges = [r for r in sink.records if r["BUILD_LIMITS_EVENT"] == "gauges"]
    counted = sum(int(r.get("BUILD_LIMITS_SCOPE_PLACEMENTS", "0")) for r in gauges)
    return span.finished, counted


def test_a_quick_successful_placement_is_counted_not_traced() -> None:
    """The total stays available from the gauges snapshot."""
    assert _launch("summary") == ([], 1), "counted, not traced"


def test_a_placement_is_counted_when_no_span_can_be_started() -> None:
    """The total does not depend on the tracer working."""
    assert _launch("summary", traced=False) == ([], 1), "counted without a span"


def test_a_slow_placement_is_still_traced() -> None:
    """A placement of one second or more is evidence worth its own record."""
    assert _launch("summary", seconds=1.0) == (["admitted"], 0), "traced, not counted"


def test_the_gauge_record_totals_every_summarized_placement() -> None:
    """Several placements keep their count and the longest of them."""
    sink = RecordingSink()
    supervisor = Supervisor(
        SupervisorConfig(),
        clock=lambda: 100.0,
        telemetry=SupervisorTelemetry(metrics=Metrics(sink)),
    )
    with supervisor.selector:
        for seconds in (0.2, 0.7, 0.1):
            supervisor.summaries.totals.note_placement(seconds)
        supervisor.gauges.sample(100.0)
        supervisor.gauges.publish(100.0, force=True)

    gauges = sink.of_event("gauges")[-1]
    assert gauges["BUILD_LIMITS_SCOPE_PLACEMENTS"] == "3", "every placement counts"
    longest = float(gauges["BUILD_LIMITS_SCOPE_PLACEMENT_SECONDS_MAX"])
    assert longest == pytest.approx(0.7), "the longest is kept"


def test_a_refused_gauge_record_leaves_the_totals_unsettled() -> None:
    """Only an accepted record starts the next interval of the totals."""
    sink = RefusingSink()
    sink.refusing = True
    supervisor = Supervisor(
        SupervisorConfig(),
        clock=lambda: 100.0,
        telemetry=SupervisorTelemetry(metrics=Metrics(sink)),
    )
    totals = supervisor.summaries.totals
    with supervisor.selector:
        totals.note_placement(0.2)
        supervisor.gauges.sample(100.0)
        supervisor.gauges.publish(100.0, force=True)
        assert totals.scope_placements == 1, "a refused record settles nothing"

        sink.refusing = False
        supervisor.gauges.publish(100.0, force=True)

    assert totals.scope_placements == 0, "an accepted record settles the totals"
    assert sink.of_event("gauges")[-1]["BUILD_LIMITS_SCOPE_PLACEMENTS"] == "1", (
        "and that record carried the count"
    )


def test_the_accumulator_reads_the_totals_and_leaves_them() -> None:
    """Settling an interval is the accumulator's; the totals are the publisher's."""
    totals = SummaryTotals()
    totals.note_placement(0.2)
    accumulator = GaugeAccumulator(totals=totals)

    record = accumulator.record({}, 0.0)
    accumulator.settle({}, 0.0, accepted=True)

    assert record["scope_placements"] == 1, "the record carries the count"
    assert totals.scope_placements == 1, "and the accumulator leaves it"


def test_the_totals_are_capped_where_the_record_is_built() -> None:
    """A count past the schema's largest number is written as that number."""
    totals = SummaryTotals(scope_placements=MAX_COUNTER + 1)
    totals.note_rank(RankEvent.SHIM_RANK_FALLBACK, MAX_COUNTER + 5)

    record = GaugeAccumulator(totals=totals).record({}, 0.0)

    assert record["scope_placements"] == MAX_COUNTER, "placements are capped"
    assert record["shim_rank_fallbacks"] == MAX_COUNTER, "ranking totals are capped"


def test_a_publisher_is_not_built_without_explicit_totals() -> None:
    """No default can collect counts that no producer reaches."""
    with pytest.raises(TypeError, match="totals"):
        GaugeAccumulator()  # ty: ignore[missing-argument]  # the omission is the subject
    with pytest.raises(TypeError, match="accumulator"):
        GaugePublisher(Metrics(RecordingSink()), dict)  # ty: ignore[missing-argument]  # the omission is the subject


def test_a_failed_placement_is_still_traced() -> None:
    """Every outcome other than admitted keeps its span."""
    assert _launch("summary", connected=False) == (["requester_gone"], 0), (
        "a failure keeps its span"
    )


def test_each_mode_traces_every_placement() -> None:
    """The diagnosis setting restores the individual records."""
    assert _launch("each") == (["admitted"], 0), "traced, not counted"


@pytest.mark.parametrize(
    ("stop", "stop_mode"),
    [
        (Supervisor.request_graceful_stop, "graceful"),
        (lambda supervisor: supervisor.admission.begin_closing(), "graceful"),
        (Supervisor.request_stop, "immediate"),
    ],
    ids=["graceful-stop", "admission-closing", "immediate-stop"],
)
def test_a_placement_that_succeeds_during_a_stop_keeps_its_span(
    stop: cabc.Callable[[Supervisor], object], stop_mode: str
) -> None:
    """A stop is evidence, so its placements are traced and not counted."""
    span = _Span()

    assert _launch("summary", stop=stop, span=span) == (["admitted"], 0), (
        "traced, not counted"
    )
    assert span.stop_modes == [stop_mode], "the span names the stop"
