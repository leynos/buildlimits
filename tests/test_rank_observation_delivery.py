"""Ranking diagnostics remain observable when outcome recording is disabled."""

import typing as typ
from pathlib import Path

import pytest
from concrete_rustc import concrete_rustc
from ranking_test_helpers import ranking_harness

from buildlimits import request_composer
from buildlimits.compiler_shim import OOM_REPORT_VARIABLE, ShimError
from buildlimits.oom_rank import OomRanker
from buildlimits.rank_refusal_reporter import RefusalReporter
from buildlimits.request_composer import RankedLaunch, Unlabelled
from buildlimits.request_labels import Ranking
from buildlimits.supervisor_label_polling import poll_labels

if typ.TYPE_CHECKING:
    from cache_recovery_harness import HarnessFactory
    from conftest import RecordingSink


def test_failed_shim_is_counted_with_recording_off(
    tmp_path: Path,
    recovery_harnesses: HarnessFactory,
    metric_sink: RecordingSink,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unavailable shim counts every fallback without opening a recorder."""
    harness = ranking_harness(recovery_harnesses, metric_sink)
    labels = harness.supervisor.groups.labels
    assert harness.supervisor.settings.cache_outcomes == "off", (
        "exercise ranking-only setup"
    )
    compiler = concrete_rustc(tmp_path)

    def fail(_root: Path, _compiler: str) -> Path:
        """Reject installation without disclosing the injected error text."""
        raise ShimError("secret path", "shim_install_failed")

    monkeypatch.setattr(request_composer, "install_shim", fail)
    for group in ("g1", "g2"):
        launch = labels.prepare_and_compose(
            (str(compiler), "--crate-name", "x"), {}, group, "/"
        )
        assert isinstance(launch, Unlabelled), "retain fallback cache policy"
    first, second = metric_sink.of_event("shim_rank_fallback")
    assert first["BUILD_LIMITS_SHIM_RANK_REASON"] == "shim_install_failed", (
        "closed reason"
    )
    assert second["BUILD_LIMITS_SHIM_RANK_FALLBACKS"] == "2", "count each fallback"
    assert "secret" not in str((first, second)), "no exception text enters metrics"


@pytest.mark.parametrize(
    "case",
    [
        ("primary", "missing", "primary report cannot be read"),
        ("reserve", "missing", "reserve report cannot be read"),
        ("prepare", "other", "channel cannot be prepared"),
    ],
)
def test_channel_faults_are_counted_with_one_operator_warning(
    recovery_harnesses: HarnessFactory,
    metric_sink: RecordingSink,
    capsys: pytest.CaptureFixture[str],
    case: tuple[str, str, str],
) -> None:
    """Independent channel faults preserve wrapping and bounded diagnostics."""
    operation, category, warning = case
    harness = ranking_harness(recovery_harnesses, metric_sink)
    labels = harness.supervisor.groups.labels
    report = harness.supervisor.settings.socket_path.parent / "oom-rank.report"
    if operation == "prepare":
        report.mkdir()
    compiler = concrete_rustc(report.parent)
    arguments = (str(compiler), "--crate-name", "x")
    launch = labels.prepare_and_compose(arguments, {}, "g1", "/")
    assert isinstance(launch, RankedLaunch), (
        "diagnostic failure never disables wrapping"
    )
    if operation == "prepare":
        labels.prepare_and_compose(arguments, {}, "g2", "/")
        assert not launch.env[OOM_REPORT_VARIABLE], (
            "do not advertise failed preparation"
        )
    else:
        failed = (
            report
            if operation == "primary"
            else report.with_name(report.name + ".reserve")
        )
        failed.unlink()
        poll_labels(labels)
        poll_labels(labels)
    first, second = metric_sink.of_event("rank_report_failure")
    assert first["BUILD_LIMITS_RANK_REPORT_OPERATION"] == operation, "closed boundary"
    assert first["BUILD_LIMITS_RANK_REPORT_CATEGORY"] == category, "bounded error class"
    assert second["BUILD_LIMITS_RANK_REPORT_FAILURES"] == "2", (
        "count each failed operation"
    )
    output = capsys.readouterr().err
    assert output.count(warning) == 1, "one operator warning for repeated faults"
    assert str(report.parent) not in output, "paths never reach the warning"
    assert harness.supervisor.admission.healthy, (
        "continue admission after a diagnostic fault"
    )


def _prepared_ranking(tmp_path: Path) -> tuple[Ranking, OomRanker, list[str]]:
    """Prepare local report channels for delivery tests without a supervisor.

    Returns
    -------
    tuple[Ranking, OomRanker, list[str]]
        The report owner, refusal counter and captured warning messages.
    """
    messages: list[str] = []
    ranker = OomRanker(messages.append)
    reporter = RefusalReporter(650, ranker, messages.append)
    ranking = Ranking(650, tmp_path / "report", reporter=reporter)
    ranking.prepare_request({})
    return ranking, ranker, messages


def test_consuming_report_does_not_count_or_log_before_explicit_delivery(
    tmp_path: Path,
) -> None:
    """Taking bytes changes only report cursor and parser state."""
    ranking, ranker, messages = _prepared_ranking(tmp_path)
    ranking.report.write_bytes(b"invalid\n")
    batch = ranking.take_report()
    assert batch.reasons == ("invalid",), "decode the observed record"
    assert not messages, "read step offers no journal diagnostic"
    assert ranker.failures == 0, "read step changes no refusal count"
    assert not ranking.take_report().reasons, "consumed evidence is not returned twice"
    ranking.reporter.observe(batch.reasons[0])
    assert len(messages) == 1, "the explicit command owns diagnostic delivery"


def test_observer_fault_is_bounded_and_preserves_refusal_count() -> None:
    """A broken observer is visible while each ranking still completes."""
    messages: list[str] = []

    def fail(_reason: str, _count: int) -> None:
        """Reject the injected observation at its boundary."""
        error = RuntimeError("secret diagnostic")
        error.add_note("injected ranking observer fault")
        raise error

    ranker = OomRanker(messages.append, failure_observer=fail)
    ranker.observe_failure("other")
    ranker.observe_failure("other")
    assert ranker.failures == 2, "count independently of the observer"
    (message,) = messages
    assert message == "OOM ranking failure observer failed (not logged again)", (
        "bounded fault"
    )


def _repeat_faults(ranking: Ranking, reporter: RefusalReporter) -> None:
    """Deliver the same fallback and channel fault over two polling cycles."""
    for _ in range(2):
        reporter.fallback("shim_install_failed")
        failure = ranking.report_refusals()
        assert failure is not None, "the missing primary remains observable"
        reporter.report_failure(failure)


def test_channel_loss_and_fallback_do_not_mask_reserve_evidence(tmp_path: Path) -> None:
    """Independent diagnostics share a sink without spending each other's budget."""
    ranking, ranker, messages = _prepared_ranking(tmp_path)
    ranking.report.unlink()
    ranking.reserve.write_bytes(b"")

    _repeat_faults(ranking, ranking.reporter)

    assert ranker.failures == 1, "the reserve contributes exactly one refusal"
    fallback, refusal, fault = messages
    assert "shim_install_failed" in fallback, "report the launch fallback"
    assert "refusals=1" in refusal, "deliver surviving evidence before the fault"
    assert "primary" in fault and "missing" in fault, "identify the lost channel"
