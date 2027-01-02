"""Successful placements and store writes are summarized; nothing else is."""

import json
import typing as typ

import pytest
from conftest import RecordingSink, RefusingSink
from hypothesis import given
from hypothesis import strategies as st
from outcome_shell_test_support import (
    FakeWriter,
    OutcomeWorldOptions,
    make_outcome_world,
)

from buildlimits.config import ConfigError, SupervisorConfig, from_mapping, validate
from buildlimits.journal_success import JournalPolicy
from buildlimits.metrics import Metrics
from buildlimits.metrics_query import Window
from buildlimits.metrics_records import SUPERVISOR_UNIT, _decode
from buildlimits.metrics_report import report
from buildlimits.outcome_ports import StoreResult
from buildlimits.outcome_telemetry import READING_SUMMARY_SECONDS, OutcomeTelemetry
from buildlimits.predict.observer_accounting import observer_accounting
from buildlimits.tracing import JournalTracer

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.metrics_records import Record
    from buildlimits.outcome_vocabulary import StoreOperation, StoreReason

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
    telemetry = OutcomeTelemetry(Metrics(sink), policy=JournalPolicy(summarizes=True))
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
def test_every_unclean_store_result_is_written_at_once(
    reason: str, discarded: int
) -> None:
    """Failures and discards keep their own record and fields."""
    sink = RecordingSink()
    telemetry = OutcomeTelemetry(Metrics(sink), policy=JournalPolicy(summarizes=True))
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
    sink = RefusingSink()
    telemetry = OutcomeTelemetry(Metrics(sink), policy=JournalPolicy(summarizes=True))
    _store(telemetry)
    sink.refusing = True
    telemetry.flush(0.0, force=True)
    sink.refusing = False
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
    telemetry = OutcomeTelemetry(
        Metrics(sink), policy=JournalPolicy(summarizes=summarize)
    )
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
def test_summary_and_each_give_the_same_totals(
    steps: list[tuple[typ.Any, ...]],
) -> None:
    """Summaries never change a total, including a stop inside a period."""
    assert _totals(steps, summarize=True) == _totals(steps, summarize=False), (
        "both modes report the same totals"
    )


class _SpanSink(RecordingSink):
    """Keep the trace records a tracer exports."""

    def emit_trace(self, record: cabc.Mapping[str, str]) -> None:
        """Keep an independent copy of one span record."""
        self.records.append(dict(record))


def test_the_quiet_point_span_is_written_only_when_asked_for() -> None:
    """The one-second gate decision has no reader and is covered by counters."""
    sinks, spans = {}, {}
    for summarize in (True, False):
        sinks[summarize], spans[summarize] = RecordingSink(), _SpanSink()
        telemetry = OutcomeTelemetry(
            Metrics(sinks[summarize]),
            JournalTracer("supervisor", spans[summarize]),
            policy=JournalPolicy(summarizes=summarize),
        )
        telemetry.selection(is_quiet=False)
        telemetry.selection(is_quiet=True)
        telemetry.selection(is_quiet=False)
        telemetry.flush(0.0, force=True)
    assert [
        record["BUILD_LIMITS_TRACE_OUTCOME"] for record in spans[False].records
    ] == ["cancelled", "completed", "cancelled"], "each mode traces every decision"
    assert not spans[True].records, "summary mode traces none"
    (counted,) = sinks[True].records
    assert counted["BUILD_LIMITS_SELECTIONS"] == "3", "every decision is counted"
    assert counted["BUILD_LIMITS_SELECTIONS_QUIET"] == "1", "quiet ones apart"
    assert not sinks[False].records, "the spans already tell each mode"


def test_the_real_shell_summarizes_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The setting reaches the telemetry the production shell builds.

    A single result says ``store_events`` 1 in either mode, so only the record
    shape tells a summary from a record of its own.
    """
    default = SupervisorConfig().journal_success_records
    assert default == "summary", "summaries are what a host gets unasked"

    def shapes(mode: str) -> list[str | None]:
        """Drive one clean append through a shell and read what it wrote."""
        writer = FakeWriter()
        pending = [StoreResult("append", "none", 2, 0)]
        monkeypatch.setattr(
            writer, "take_results", lambda: (pending.pop(),) if pending else ()
        )
        options = OutcomeWorldOptions(writer=writer, record_mode=mode)
        world = make_outcome_world(tmp_path / mode, options)
        world.shell.on_tick(0.0)
        world.shell.close()
        return [
            str(fields["record_shape"]) if "record_shape" in fields else None
            for event, fields in world.metrics.events
            if event == "outcome_store"
        ]

    assert shapes(default) == ["2"], "the clean result arrives as a summary"
    assert shapes("each") == [None], "each writes the result itself"


def test_a_refused_reading_summary_is_kept_for_the_next_one() -> None:
    """A journal that refuses a summary loses no decision."""
    sink = RefusingSink()
    telemetry = OutcomeTelemetry(Metrics(sink), policy=JournalPolicy(summarizes=True))
    sink.refusing = True
    telemetry.selection(is_quiet=True)
    telemetry.flush(0.0, force=True)
    sink.refusing = False
    telemetry.selection(is_quiet=False)
    telemetry.flush(1.0, force=True)
    (counted,) = sink.records
    assert counted["BUILD_LIMITS_SELECTIONS"] == "2", "both decisions arrive"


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


# Appended rows are those of clean ``append`` results: 3 + 2. Discarded rows are
# those of both failures: 4 + 6. A compaction retains rows and a seal releases
# them, so their 40 and 17 are in neither total.
_MIXED = (
    ("append", "none", 3, 0),
    ("append", "none", 2, 0),
    ("compact", "none", 40, 0),
    ("seal", "none", 17, 0),
    ("append", "save_failed", 0, 4),
    ("compact", "save_failed", 0, 6),
)


@pytest.mark.parametrize("summarize", [True, False], ids=["summary", "each"])
def test_the_report_totals_appended_and_discarded_rows(*, summarize: bool) -> None:
    """Both modes give the totals worked out by hand for a mixed workload."""
    sink = RecordingSink()
    telemetry = OutcomeTelemetry(
        Metrics(sink), policy=JournalPolicy(summarizes=summarize)
    )
    for operation, reason, records, discarded in _MIXED:
        _store(telemetry, operation, reason, records=records, discarded=discarded)
    telemetry.flush(0.0, force=True)

    window = Window(_as_records(sink.records), 3600, False)
    outcomes = typ.cast("dict[str, typ.Any]", report(window)["cache_outcomes"])

    store = outcomes["store"]
    assert (store["appended"], store["discarded"]) == (5, 10), store
