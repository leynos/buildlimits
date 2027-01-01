"""Successful placements and store writes are summarized; nothing else is."""

import json
import socket
import types
import typing as typ

import pytest
from conftest import RecordingSink
from groups_helpers import FakeGroups, admit_group
from hypothesis import given
from hypothesis import strategies as st
from outcome_shell_test_support import (
    FakeWriter,
    OutcomeWorldOptions,
    make_outcome_world,
)

from buildlimits.config import ConfigError, SupervisorConfig, from_mapping, validate
from buildlimits.metrics import Metrics
from buildlimits.metrics_query import Window
from buildlimits.metrics_records import SUPERVISOR_UNIT, _decode
from buildlimits.metrics_report import report
from buildlimits.outcome_ports import StoreResult
from buildlimits.outcome_telemetry import READING_SUMMARY_SECONDS, OutcomeTelemetry
from buildlimits.predict.observer_accounting import observer_accounting
from buildlimits.supervisor import Supervisor, SupervisorTelemetry

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.metrics import MetricsPort
    from buildlimits.metrics_records import Record
    from buildlimits.outcome_vocabulary import StoreOperation, StoreReason
    from buildlimits.requesters import Pending
    from buildlimits.tracing import JournalTracer

STORE_OPERATIONS = ("load", "append", "compact", "seal", "salt")


def _as_records(records: cabc.Sequence[cabc.Mapping[str, str]]) -> tuple[Record, ...]:
    """Decode emitted records as the report reads them from the journal."""
    return _decode(
        [
            json.dumps(dict(record) | {"_SYSTEMD_USER_UNIT": SUPERVISOR_UNIT})
            for record in records
        ],
        "all",
    )


def _store(
    telemetry: OutcomeTelemetry,
    operation: str = "append",
    reason: str = "none",
    **counts: int,
) -> None:
    """Publish one writer result, a clean single-row append by default."""
    telemetry.store_result(
        StoreResult(
            typ.cast("StoreOperation", operation),
            typ.cast("StoreReason", reason),
            counts.get("records", 1),
            counts.get("discarded", 0),
        )
    )


def _events(sink: RecordingSink) -> list[dict[str, str]]:
    """Return the store records the sink received."""
    return [
        record
        for record in sink.records
        if record["BUILD_LIMITS_EVENT"] == "outcome_store"
    ]


def test_the_setting_defaults_to_summary_and_accepts_each() -> None:
    """An operator chooses individual records for a diagnosis."""
    assert SupervisorConfig().journal_success_records == "summary", (
        "summary is the default"
    )
    chosen = validate(from_mapping({"journal_success_records": "each"}))
    assert chosen.journal_success_records == "each", "each is accepted"
    with pytest.raises(ConfigError, match="journal_success_records"):
        validate(from_mapping({"journal_success_records": "none"}))


def test_clean_store_results_are_summed_once_a_period() -> None:
    """A period's clean appends become one record that says how many there were."""
    sink = RecordingSink()
    telemetry = OutcomeTelemetry(Metrics(sink), summarize=True)
    telemetry.flush(0.0)
    for _ in range(3):
        _store(telemetry, records=2)
    assert not _events(sink), "nothing is written inside the period"
    telemetry.flush(READING_SUMMARY_SECONDS)
    (summary,) = _events(sink)
    assert summary["BUILD_LIMITS_STORE_EVENTS"] == "3", "the summary counts its results"
    assert summary["BUILD_LIMITS_STORE_RECORDS"] == "6", "the rows are summed"
    assert summary["BUILD_LIMITS_STORE_OPERATION"] == "append", (
        "one record per operation"
    )


@pytest.mark.parametrize(
    ("reason", "discarded"),
    [("save_failed", 1), ("corrupt", 0), ("none", 2), ("archive_backlog", 0)],
)
def test_every_unclean_store_result_is_written_at_once(reason, discarded) -> None:
    """Failures and discards keep their own record and fields."""
    sink = RecordingSink()
    telemetry = OutcomeTelemetry(Metrics(sink), summarize=True)
    _store(telemetry, reason=reason, discarded=discarded)
    _store(telemetry, reason=reason, discarded=discarded)
    assert len(_events(sink)) == 2, "each unclean result is its own record"
    assert [r["BUILD_LIMITS_STORE_EVENTS"] for r in _events(sink)] == ["1", "1"], (
        "each says how many operations it stands for"
    )
    assert all("BUILD_LIMITS_RECORD_SHAPE" not in r for r in _events(sink)), (
        "neither is a summary"
    )


def test_a_refused_summary_is_kept_for_the_next_period() -> None:
    """A transport failure does not lose the counts it could not send."""
    sink = RecordingSink()
    telemetry = OutcomeTelemetry(Metrics(sink), summarize=True)
    _store(telemetry)
    telemetry._metrics = typ.cast(
        "MetricsPort", types.SimpleNamespace(emit=lambda *_a, **_k: False)
    )
    telemetry.flush(0.0, force=True)
    telemetry._metrics = Metrics(sink)
    telemetry.flush(1.0, force=True)
    assert _events(sink)[0]["BUILD_LIMITS_STORE_EVENTS"] == "1", (
        "the refused count is sent later"
    )


_STEPS = st.lists(
    st.one_of(
        st.tuples(
            st.just("store"),
            st.sampled_from(STORE_OPERATIONS),
            st.sampled_from(("none", "save_failed", "expired")),
            st.integers(0, 5),
            st.integers(0, 2),
        ),
        st.tuples(st.just("tick"), st.floats(0.0, 90.0)),
    ),
    max_size=40,
)


def _totals(steps: list[tuple[typ.Any, ...]], *, summarize: bool) -> tuple[object, ...]:
    """Run one sequence, stop the supervisor and read both journal readers."""
    sink = RecordingSink()
    telemetry = OutcomeTelemetry(Metrics(sink), summarize=summarize)
    now = 0.0
    for step in steps:
        if step[0] == "tick":
            now += step[1]
            telemetry.flush(now)
        else:
            _, operation, reason, records, discarded = step
            _store(telemetry, operation, reason, records=records, discarded=discarded)
    telemetry.flush(now, force=True)
    records = _as_records(sink.records)
    observed = observer_accounting(records)
    return (
        typ.cast(
            "dict[str, object]",
            report(Window(records, 3600, False))["cache_outcomes"],
        ).get("store"),
        observed.store_records,
        observed.store_discarded,
        dict(observed.by_store_operation),
        dict(observed.by_store_reason),
    )


@given(_STEPS)
def test_summary_and_each_give_the_same_totals(steps) -> None:
    """Summaries never change a total, including a stop inside a period."""
    assert _totals(steps, summarize=True) == _totals(steps, summarize=False), (
        "both modes report the same totals"
    )


def test_the_quiet_point_span_is_written_only_when_asked_for() -> None:
    """The one-second gate decision has no reader and is covered by counters."""
    started: list[str] = []

    def start(name: str) -> object:
        """Return a span that records how it ended."""
        return types.SimpleNamespace(
            finish=lambda *, outcome: started.append(f"{name}:{outcome}")
        )

    tracer = typ.cast("JournalTracer", types.SimpleNamespace(start=start))
    sinks = {}
    for summarize in (True, False):
        sinks[summarize] = RecordingSink()
        telemetry = OutcomeTelemetry(
            Metrics(sinks[summarize]), tracer, summarize=summarize
        )
        telemetry.selection(is_quiet=False)
        telemetry.selection(is_quiet=True)
        telemetry.selection(is_quiet=False)
        telemetry.flush(0.0, force=True)
    assert started == [
        "admission_selection:cancelled",
        "admission_selection:completed",
        "admission_selection:cancelled",
    ], "only the each mode traces"
    (counted,) = sinks[True].records
    assert counted["BUILD_LIMITS_SELECTIONS"] == "3", "every decision is counted"
    assert counted["BUILD_LIMITS_SELECTIONS_QUIET"] == "1", "quiet ones apart"
    assert not sinks[False].records, "the spans already tell each mode"


def test_the_real_shell_summarizes_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The setting reaches the telemetry the production shell builds."""
    writer = FakeWriter()
    pending = [StoreResult("append", "none", 2, 0)]
    monkeypatch.setattr(writer, "results", lambda: (pending.pop(),) if pending else ())
    options = OutcomeWorldOptions(
        writer=writer,
        record_mode=SupervisorConfig().journal_success_records,
    )
    world = make_outcome_world(tmp_path, options)
    world.shell.on_tick(0.0)
    world.shell.close()
    stores = [
        fields for event, fields in world.metrics.events if event == "outcome_store"
    ]
    assert [fields.get("store_events") for fields in stores] == [1], (
        "the clean result arrives as a summary"
    )


def test_a_refused_reading_summary_is_kept_for_the_next_one() -> None:
    """A journal that refuses a summary loses no decision."""
    sink = RecordingSink()
    telemetry = OutcomeTelemetry(Metrics(sink), summarize=True)
    metrics = telemetry._metrics
    telemetry._metrics = typ.cast(
        "MetricsPort", types.SimpleNamespace(emit=lambda *_a, **_k: False)
    )
    telemetry.selection(is_quiet=True)
    telemetry.flush(0.0, force=True)
    telemetry._metrics = metrics
    telemetry.selection(is_quiet=False)
    telemetry.flush(1.0, force=True)
    (counted,) = sink.records
    assert counted["BUILD_LIMITS_SELECTIONS"] == "2", "both decisions arrive"


class _Span:
    """Record how a placement span ended, if it did."""

    def __init__(self) -> None:
        """Start unfinished."""
        self.finished: list[str] = []

    def finish(self, *, outcome: str, **_fields: object) -> None:
        """Keep the terminal outcome."""
        self.finished.append(outcome)


def _launch(
    mode: str, *, seconds: float = 0.0, connected: bool = True, traced: bool = True
) -> tuple[list[str], int]:
    """Place one group, taking ``seconds`` on the supervisor's clock."""
    now = [0.0]
    sink = RecordingSink()
    supervisor = Supervisor(
        SupervisorConfig(journal_success_records=mode),
        clock=lambda: now[0],
        telemetry=SupervisorTelemetry(metrics=Metrics(sink)),
    )
    span = _Span()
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
            supervisor.gauges.accumulator.note_placement(seconds)
        supervisor.gauges.sample(100.0)
        supervisor.gauges.publish(100.0, force=True)

    gauges = sink.of_event("gauges")[-1]
    assert gauges["BUILD_LIMITS_SCOPE_PLACEMENTS"] == "3", "every placement counts"
    longest = float(gauges["BUILD_LIMITS_SCOPE_PLACEMENT_SECONDS_MAX"])
    assert longest == pytest.approx(0.7), "the longest is kept"


def test_a_failed_placement_is_still_traced() -> None:
    """Every outcome other than admitted keeps its span."""
    assert _launch("summary", connected=False) == (["requester_gone"], 0), (
        "a failure keeps its span"
    )


def test_each_mode_traces_every_placement() -> None:
    """The diagnosis setting restores the individual records."""
    assert _launch("each") == (["admitted"], 0), "traced, not counted"


def test_a_report_says_when_records_are_newer_than_it_reads() -> None:
    """Totals that may be low are flagged rather than silently undercounted."""
    base = {
        "BUILD_LIMITS_SCHEMA": "1",
        "BUILD_LIMITS_SOURCE": "supervisor",
        "BUILD_LIMITS_EVENT": "outcome_store",
    }
    quiet = report(
        Window(_as_records([base | {"BUILD_LIMITS_RECORD_SHAPE": "2"}]), 60, False)
    )
    loud = report(
        Window(_as_records([base | {"BUILD_LIMITS_RECORD_SHAPE": "3"}]), 60, False)
    )
    assert "newer_shape_records" not in quiet, "the known shape is not flagged"
    assert loud["newer_shape_records"] == 1, "the newer shape is flagged"
