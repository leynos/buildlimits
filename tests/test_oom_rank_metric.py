"""The OOM ranker's failure count reaches the metrics, bounded and unlabelled.

The first refused score is journalled once, so the journal alone cannot say how
many compiles ran unranked. A closed-vocabulary ``oom_rank_failure`` event
carries that count: one record per refused ranking, naming only a bounded
reason, never a path, pid or group.
"""

import errno
import typing as typ
from pathlib import Path

import pytest
from journal_fixtures import journal_lines, journal_runner
from supervisor_helpers import supervisor

from buildlimits import oom_rank
from buildlimits.journal_priority import Priority
from buildlimits.metrics_query import query
from buildlimits.metrics_report import report

if typ.TYPE_CHECKING:
    from conftest import RecordingSink

    from buildlimits.supervisor import Supervisor

__all__ = ["supervisor"]  # Re-exported so pytest finds the fixture here.

CHILD_PID = 4_194_305


def _refusing(reasons: list[str]) -> oom_rank.OomRanker:
    """Build a ranker over an empty ``/proc`` that records each failure reason."""
    return oom_rank.OomRanker(
        log=lambda _line: None,
        proc_root=Path("/nonexistent-proc"),
        failure_observer=lambda reason, _count: reasons.append(reason),
    )


def test_each_failed_ranking_notifies_the_observer_once() -> None:
    """Every refusal is observed, though only the first is journalled."""
    reasons: list[str] = []
    ranker = _refusing(reasons)

    assert not ranker.rank(CHILD_PID, 800, group_id="g1"), "the child is unranked"
    assert not ranker.rank(CHILD_PID, 800, group_id="g2"), "the child is unranked"

    assert reasons == ["gone", "gone"], "one bounded reason per failed ranking"


def test_a_ranked_child_does_not_notify_the_observer(tmp_path: Path) -> None:
    """A successful ranking is not a failure."""
    score = tmp_path / str(CHILD_PID) / "oom_score_adj"
    score.parent.mkdir()
    score.write_text("100\n", encoding="ascii")
    reasons: list[str] = []
    ranker = oom_rank.OomRanker(
        log=lambda _line: None,
        proc_root=tmp_path,
        failure_observer=lambda reason, _count: reasons.append(reason),
    )

    assert ranker.rank(CHILD_PID, 800, group_id="g1"), "the child was ranked"
    assert not reasons, reasons


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (errno.EACCES, "denied"),
        (errno.EPERM, "denied"),
        (errno.ENOENT, "gone"),
        (errno.ESRCH, "gone"),
        (errno.EINVAL, "invalid"),
        (errno.EIO, "other"),
    ],
)
def test_an_error_maps_to_one_bounded_reason(code: int, reason: str) -> None:
    """Whatever the kernel says, the observer sees a token from a closed set."""
    assert oom_rank.failure_reason(OSError(code, "secret text")) == reason, (
        "the reason is chosen from the errno alone"
    )
    assert oom_rank.failure_reason(OSError("no errno")) == "other", "no errno is other"


def _refusing_ranker(supervisor: Supervisor, metrics: object) -> oom_rank.OomRanker:
    """Point the supervisor's ranker at an empty ``/proc`` and its own metrics."""
    supervisor.metrics = typ.cast("typ.Any", metrics)
    ranker = supervisor.groups.oom_ranker
    ranker.log = lambda _line: None
    ranker.proc_root = Path("/nonexistent-proc")
    return ranker


def test_the_supervisor_emits_one_metric_per_failed_ranking(
    supervisor: Supervisor, metrics: object, metric_sink: RecordingSink
) -> None:
    """The supervisor's ranker reports each refusal with a bounded reason."""
    ranker = _refusing_ranker(supervisor, metrics)

    ranker.rank(CHILD_PID, 800, group_id="g-secret")

    records = metric_sink.of_event("oom_rank_failure")
    assert len(records) == 1, "one record for one failed ranking"
    assert records[0]["BUILD_LIMITS_OOM_RANK_REFUSALS"] == "1", "the running count"
    assert records[0]["BUILD_LIMITS_OOM_RANK_REASON"] == "gone", "bounded reason"
    assert "BUILD_LIMITS_QUEUED" in records[0], "the supervisor gauges ride along"
    assert "g-secret" not in str(records), "no group identifier in the metric"


def test_the_report_counts_ranking_failures_by_reason() -> None:
    """``build-limits-metrics`` shows how many compiles ran unranked."""
    rows = [
        (
            {
                "BUILD_LIMITS_SCHEMA": "1",
                "BUILD_LIMITS_SOURCE": "supervisor",
                "BUILD_LIMITS_EVENT": "oom_rank_failure",
                "BUILD_LIMITS_OOM_RANK_REASON": reason,
            },
            float(at),
        )
        for at, reason in enumerate(["denied", "denied", "gone"])
    ]
    window = query(runner=journal_runner(journal_lines(rows)))

    transitions = typ.cast("dict[str, typ.Any]", report(window))["transitions"]

    assert transitions["oom_rank_failures"] == {"denied": 2, "gone": 1}, (
        "failures are split by their bounded reason"
    )
    assert transitions["oom_rank_failure_count"] == 3, "every failure is counted"


def test_a_refusal_storm_warns_on_the_first_and_every_hundredth(
    supervisor: Supervisor, metrics: object, metric_sink: RecordingSink
) -> None:
    """Every refusal is recorded with its running count; few are warnings."""
    ranker = _refusing_ranker(supervisor, metrics)

    for _ in range(250):
        ranker.rank(CHILD_PID, 800, group_id="g1")

    pairs = [
        (int(record["BUILD_LIMITS_OOM_RANK_REFUSALS"]), priority)
        for record, priority in zip(
            metric_sink.records, metric_sink.priorities, strict=True
        )
        if record["BUILD_LIMITS_EVENT"] == "oom_rank_failure"
    ]
    assert [count for count, _ in pairs] == list(range(1, 251)), (
        "all 250 are counted, with a running total"
    )
    warned = [count for count, priority in pairs if priority is Priority.WARNING]
    assert warned == [1, 100, 200], "the first, then once per hundred"
