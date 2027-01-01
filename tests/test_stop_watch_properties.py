"""Stop-stage and reporting schedules preserve their timing invariants."""

import itertools

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from buildlimits.stop_watch import StopBounds, StopStage, StopWatch

_DRAINS = st.floats(
    min_value=0.01,
    max_value=1_000_000.0,
    allow_nan=False,
    allow_infinity=False,
)
_ELAPSED = st.floats(
    min_value=0.0,
    max_value=10_000_000.0,
    allow_nan=False,
    allow_infinity=False,
)
_STAGE_ORDER = {
    StopStage.DRAINING: 0,
    StopStage.SLOW: 1,
    StopStage.BLOCKED: 2,
}


@given(drain_seconds=_DRAINS)
def test_derived_bounds_keep_their_order_for_any_drain_timeout(
    drain_seconds: float,
) -> None:
    """The interval, warning and blocked bounds remain ordered across drains."""
    bounds = StopBounds.from_drain_timeout(drain_seconds)

    assert 0 < bounds.interval <= bounds.warn_after < bounds.blocked_after, (
        "positive, ordered bounds"
    )
    assert bounds.interval == min(60.0, drain_seconds / 2), (
        "repeat at half the drain budget up to one minute"
    )
    assert bounds.blocked_after == drain_seconds * 5, "block after five drain periods"


@given(
    drain_seconds=_DRAINS,
    elapsed=_ELAPSED,
    additional=st.floats(
        min_value=0.0,
        max_value=10_000_000.0,
        allow_nan=False,
        allow_infinity=False,
    ),
)
def test_stop_stage_never_moves_back_as_elapsed_time_increases(
    drain_seconds: float, elapsed: float, additional: float
) -> None:
    """A later elapsed time cannot produce an earlier report stage."""
    bounds = StopBounds.from_drain_timeout(drain_seconds)
    earlier = bounds.stage_at(elapsed)
    later = bounds.stage_at(elapsed + additional)

    assert _STAGE_ORDER[earlier] <= _STAGE_ORDER[later], "a stop stage cannot regress"


@given(
    drain_seconds=_DRAINS,
    elapsed_values=st.lists(_ELAPSED, min_size=1, max_size=60).map(sorted),
)
@example(drain_seconds=120.0, elapsed_values=[599.0, 600.0])
def test_report_claims_wait_for_the_warning_and_respect_the_interval(
    drain_seconds: float, elapsed_values: list[float]
) -> None:
    """Increasing ticks claim no early or too closely spaced reports."""
    bounds = StopBounds.from_drain_timeout(drain_seconds)
    watch = StopWatch(bounds)
    watch.begin(0.0)
    due = [(elapsed, watch.claim_due_stage(elapsed)) for elapsed in elapsed_values]
    claimed = [(elapsed, stage) for elapsed, stage in due if stage is not None]

    assert bool(claimed) == (elapsed_values[-1] >= bounds.warn_after), (
        "a due report is claimed"
    )
    assert all(elapsed >= bounds.warn_after for elapsed, _stage in claimed), (
        "no warning before the first bound"
    )
    assert all(
        next_time >= previous_time + bounds.interval
        for (previous_time, previous_stage), (next_time, next_stage) in (
            itertools.pairwise(claimed)
        )
        if previous_stage is next_stage
    ), "repeated reports respect the interval"


@pytest.mark.parametrize("drain", [2, 30, 120, 300])
def test_slow_reminders_repeat_at_the_derived_interval(drain: int) -> None:
    """Every drain budget reminds at its own interval until the stop blocks."""
    bounds = StopBounds.from_drain_timeout(float(drain))
    watch = StopWatch(bounds)
    watch.begin(0.0)

    claimed = [
        second
        for second in range(5 * drain)
        if watch.claim_due_stage(float(second)) is not None
    ]

    step = min(60, drain // 2)
    assert claimed == list(range(drain, 5 * drain, step)), "no late or missed reminder"


def test_blocked_stage_transition_is_immediate_between_slow_reminders() -> None:
    """A stage change reports at its bound, independently of the repeat interval."""
    bounds = StopBounds.from_drain_timeout(120.0)
    watch = StopWatch(bounds)
    watch.begin(0.0)

    assert watch.claim_due_stage(599.0) is StopStage.SLOW, "the slow report is due"
    assert 599.0 + bounds.interval > 600.0, "the reminder deadline is still ahead"
    assert watch.claim_due_stage(600.0) is StopStage.BLOCKED, (
        "the blocked transition reports at its bound"
    )


@given(
    first_start=st.floats(
        min_value=-1_000_000.0,
        max_value=1_000_000.0,
        allow_nan=False,
        allow_infinity=False,
    ),
    gap=st.floats(
        min_value=0.0,
        max_value=1_000_000.0,
        allow_nan=False,
        allow_infinity=False,
    ),
    time_after_second=st.floats(
        min_value=0.0,
        max_value=1_000_000.0,
        allow_nan=False,
        allow_infinity=False,
    ),
)
def test_begin_is_idempotent_for_any_later_second_start(
    first_start: float, gap: float, time_after_second: float
) -> None:
    """A repeated start preserves the first instant and elapsed duration."""
    second_start = first_start + gap
    now = second_start + time_after_second
    watch = StopWatch(StopBounds.from_drain_timeout(120.0))

    watch.begin(first_start)
    watch.begin(second_start)

    assert watch.elapsed(now) == now - first_start, (
        "a second stop cannot reset the original clock"
    )
