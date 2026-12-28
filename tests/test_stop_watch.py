"""A stop that outlasts the drain timeout is staged, loud and bounded in time."""

import pytest

from buildlimits.stop_watch import StopBounds, StopStage, StopWatch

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
    long = StopBounds.from_drain_timeout(200.0)
    assert long.interval == pytest.approx(60.0), (
        "long drain intervals stay capped at one minute"
    )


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
    assert watch.claim_due_stage(1_000.0) is None, "no stop, no report"


def test_reports_start_at_the_drain_timeout_and_repeat_at_the_interval() -> None:
    """Quiet until the drain timeout, then one report per interval."""
    watch = StopWatch(BOUNDS)
    watch.begin(1_000.0)
    due = []
    for second in range(0, 721):
        stage = watch.claim_due_stage(1_000.0 + second)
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


def test_blocked_transition_interrupts_the_periodic_schedule() -> None:
    """A blocked stage reports before the next scheduled slow reminder."""
    bounds = StopBounds.from_drain_timeout(125)
    watch = StopWatch(bounds)
    watch.begin(0)
    next_reminder = bounds.warn_after
    while next_reminder < bounds.blocked_after:
        assert watch.claim_due_stage(next_reminder) is StopStage.SLOW, (
            "each slow reminder follows the interval"
        )
        next_reminder += bounds.interval
    assert next_reminder > bounds.blocked_after, (
        "the blocked boundary falls between scheduled reminders"
    )
    assert watch.claim_due_stage(bounds.blocked_after) is StopStage.BLOCKED, (
        "the changed stage interrupts the periodic schedule"
    )
