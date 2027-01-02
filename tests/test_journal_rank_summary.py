"""Ranking fallbacks and report faults follow ``journal_success_records``."""

import datetime as dt
import json

import pytest
from conftest import RecordingSink

from buildlimits import supervisor_composition, supervisor_observability
from buildlimits.config import SupervisorConfig
from buildlimits.journal import Journal
from buildlimits.metrics import Metrics
from buildlimits.metrics_query import Window
from buildlimits.metrics_rank_report import ranking_section
from buildlimits.metrics_records import SUPERVISOR_UNIT, Record, _decode
from buildlimits.metrics_report import report
from buildlimits.rank_refusal_reporter import RefusalReporter
from buildlimits.rank_report_channel import ReportFailure
from buildlimits.supervisor import Supervisor, SupervisorTelemetry

_EVENTS = ("shim_rank_fallback", "rank_report_failure")


@pytest.mark.parametrize("mode", ["summary", "each"])
def test_rank_observations_follow_the_record_mode(mode: str) -> None:
    """Summary mode counts them in gauges; each mode writes one per event."""
    sink, warnings = RecordingSink(), []
    supervisor = Supervisor(
        SupervisorConfig(cache_mode="sccache", journal_success_records=mode),
        clock=lambda: 100.0,
        telemetry=SupervisorTelemetry(metrics=Metrics(sink)),
    )
    with supervisor.selector:
        _wiring, setup = supervisor_composition.outcome_wiring(supervisor, Journal())
        assert setup is not None, "the ranked cache mode composes a reporter"
        reporter = RefusalReporter(500, None, warnings.append, setup.emit)
        for _launch in range(2):
            reporter.fallback("no_compiler")
            reporter.report_failure(ReportFailure("primary", "denied"))
        supervisor_observability.publish_final(supervisor)
        supervisor_observability.publish_final(supervisor)

    written = [
        record["BUILD_LIMITS_EVENT"]
        for record in sink.records
        if record["BUILD_LIMITS_EVENT"] in _EVENTS
    ]
    assert len(written) == (4 if mode == "each" else 0), "single records per mode"
    gauges = sink.of_event("gauges")[-1]
    counted = (
        gauges.get("BUILD_LIMITS_SHIM_RANK_FALLBACKS"),
        gauges.get("BUILD_LIMITS_RANK_REPORT_FAILURES"),
    )
    assert counted == (("2", "2") if mode == "summary" else (None, None)), (
        "every later gauge record repeats the running totals"
    )
    assert len(warnings) == 2, "one warning per reason stays"
    decoded = _decode(
        [
            # The journal stamps every record; totals are read in that order.
            json.dumps(
                dict(record)
                | {
                    "_SYSTEMD_USER_UNIT": SUPERVISOR_UNIT,
                    "__REALTIME_TIMESTAMP": str(1_798_761_600_000_000 + index),
                }
            )
            for index, record in enumerate(sink.records)
        ],
        "all",
    )
    assert report(Window(decoded, 3600, truncated=False))["ranking"] == {
        "shim_rank_fallbacks": 2,
        "rank_report_failures": 2,
    }, "the report gives the same totals in both modes"


@pytest.mark.parametrize(
    ("totals", "expected"),
    [((1, 2, 3), 3), ((4, 5, 2), 7), ((3, 3, 3), 3)],
    ids=["rising", "restarted", "repeated"],
)
def test_the_report_adds_running_totals_across_a_restart(
    totals: tuple[int, ...], expected: int
) -> None:
    """A total that falls means a new supervisor started counting again."""
    records = tuple(
        Record(
            "supervisor",
            "gauges",
            {"shim_rank_fallbacks": str(total)},
            dt.datetime(2027, 1, 1, second=index, tzinfo=dt.UTC),
        )
        for index, total in enumerate(totals)
    )

    section = ranking_section(records)

    assert section == {"ranking": {"shim_rank_fallbacks": expected}}, "one total"
