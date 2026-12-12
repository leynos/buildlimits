"""A stop that outlasts the drain timeout is staged, loud and bounded in time."""

import pytest

from buildlimits.admission_state import Counts
from buildlimits.stop_watch import StopBounds, StopStage, StopWatch, waiting_line

BOUNDS = StopBounds.from_drain_timeout(120.0)


def test_the_bounds_follow_the_drain_timeout() -> None:
    """Changing the drain timeout moves every stage with it."""
    assert (BOUNDS.warn_after, BOUNDS.blocked_after, BOUNDS.interval) == (
        120.0,
        600.0,
        60.0,
    ), "the default stages"
    short = StopBounds.from_drain_timeout(2.0)
    assert (short.warn_after, short.blocked_after, short.interval) == (
        2.0,
        10.0,
        1.0,
    ), "a short drain timeout shortens every stage"


@pytest.mark.parametrize(
    ("elapsed", "stage"),
    [
        (0.0, StopStage.DRAINING),
        (119.9, StopStage.DRAINING),
        (120.0, StopStage.SLOW),
        (599.9, StopStage.SLOW),
        (600.0, StopStage.BLOCKED),
        (86_400.0, StopStage.BLOCKED),
    ],
)
def test_the_stage_depends_only_on_elapsed_time(
    elapsed: float, stage: StopStage
) -> None:
    """The stage boundaries are inclusive at the bound."""
    assert BOUNDS.stage_at(elapsed) is stage, f"stage at {elapsed}s"


def test_a_watch_that_never_began_reports_nothing() -> None:
    """Only a stopping supervisor has a stage."""
    watch = StopWatch(BOUNDS)
    assert watch.stage(1_000.0) is None, "no stop, no stage"
    assert watch.report_due(1_000.0) is None, "no stop, no report"


def test_reports_start_at_the_drain_timeout_and_repeat_at_the_interval() -> None:
    """Quiet until the drain timeout, then one report per interval."""
    watch = StopWatch(BOUNDS)
    watch.begin(1_000.0)
    due = []
    for second in range(0, 721):
        stage = watch.report_due(1_000.0 + second)
        if stage is not None:
            due.append((second, stage))
    assert [second for second, _stage in due] == list(range(120, 721, 60)), due
    assert due[0][1] is StopStage.SLOW, "the first report warns"
    assert due[-1][1] is StopStage.BLOCKED, "past the second bound it escalates"


def test_beginning_twice_keeps_the_first_start() -> None:
    """A graceful stop followed by an immediate one is one stop."""
    watch = StopWatch(BOUNDS)
    watch.begin(10.0)
    watch.begin(500.0)
    assert watch.elapsed(130.0) == pytest.approx(120.0), "the first start was kept"


def test_the_line_names_counts_and_never_an_identifier() -> None:
    """The line says what is awaited using counts only."""
    counts = Counts(0, 3, 0, 1, 2, 4, 0)
    line = waiting_line(StopStage.BLOCKED, 650.0, counts)
    assert line == (
        "stop blocked: waiting 650s for 0 running, 1 draining and 2 server-drain "
        "group(s) holding 3 token(s); see build-limits-status"
    ), "counts only, and a pointer at the status command"
