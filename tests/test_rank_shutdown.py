"""Shutdown publishes all readable bounded ranking evidence before its terminal record."""

import typing as typ
from pathlib import Path

import pytest
from concrete_rustc import concrete_rustc
from ranking_test_helpers import ranking_harness

from buildlimits.compiler_shim import OOM_REPORT_VARIABLE
from buildlimits.rank_report_channel import RankReportChannel

if typ.TYPE_CHECKING:
    from cache_recovery_harness import HarnessFactory
    from conftest import RecordingSink

    from buildlimits.rank_report_channel import ReportReading


_REPORTS = {
    "crosses-poll-budget": (b"other\n" * 86, False, 86),
    "full-report": (b"invalid\n" * 128, False, 128),
    "full-report-and-reserve": (b"invalid\n" * 128, True, 129),
}


@pytest.mark.parametrize(
    "case",
    [
        pytest.param((*report, is_polled), id=f"{how}-{name}")
        for name, report in _REPORTS.items()
        for how, is_polled in (("polled", True), ("unpolled", False))
    ],
)
def test_shutdown_drains_readable_report_before_terminal_record(
    recovery_harnesses: HarnessFactory,
    metric_sink: RecordingSink,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[bytes, bool, int, bool],
) -> None:
    """Finish the lifetime budget without admitting or creating any work."""
    payload, overflow, expected, is_polled = case
    harness = ranking_harness(recovery_harnesses, metric_sink)
    supervisor = harness.supervisor
    launch = supervisor.groups.labels.prepare_and_compose(
        (
            str(concrete_rustc(supervisor.settings.socket_path.parent)),
            "--crate-name",
            "x",
        ),
        {},
        "g1",
        "/",
    )
    report = Path(launch.env[OOM_REPORT_VARIABLE])
    report.write_bytes(payload)
    if overflow:
        report.with_name(report.name + ".reserve").write_bytes(b"")
    calls: list[None] = []
    original = RankReportChannel.take_new

    def observe_read(channel: RankReportChannel) -> ReportReading:
        """Count the actual bounded channel calls."""
        calls.append(None)
        return original(channel)

    monkeypatch.setattr(RankReportChannel, "take_new", observe_read)
    if is_polled:
        harness.tick()
    assert not supervisor.admission.groups and not supervisor.admission.queue, (
        "the shutdown scene contains no admitted or queued work"
    )
    supervisor._shutdown()
    refusals = metric_sink.of_event("oom_rank_failure")
    assert len(refusals) == expected, "count every complete record and the reserve once"
    assert refusals[-1]["BUILD_LIMITS_OOM_RANK_REFUSALS"] == str(expected), (
        "final total"
    )
    events = [record["BUILD_LIMITS_EVENT"] for record in metric_sink.records]
    assert events[-1] == "supervisor_stopped", "drain before terminal publication"
    assert len(calls) <= 2 + is_polled, "at most two final bounded reads"
    supervisor._shutdown()
    assert len(metric_sink.of_event("supervisor_stopped")) == 1, (
        "shutdown remains idempotent"
    )
