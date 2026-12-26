"""The stale-hold warning over every sequence of readings, not chosen ones.

The examples in ``test_recovery_stale_hold_priority.py`` drive the machine
through three histories. These properties generate the histories: whatever the
ages, modes and openings, an unbroken stale run is warned of at most once, a
reading below the limit ends the run, and a reading that warns elsewhere or has
no managed cache writes nothing.
"""

import dataclasses as dc

import hypothesis as hp
import hypothesis.strategies as st
import pytest
from cache_recovery_scenarios import retained_counts
from priority_capture import capture_lines

from buildlimits import recovery_guidance
from buildlimits.cache_modes import MODES
from buildlimits.journal_priority import Priority
from buildlimits.recovery_starvation import (
    RECOVERY_STALE_DRAIN_SECONDS as LIMIT,
)
from buildlimits.recovery_starvation import (
    RetainedDrainAge,
    StarvationReading,
)


@dc.dataclass(frozen=True, slots=True)
class Tick:
    """One idle tick's reading, reduced to what the warning depends on."""

    age: float
    mode: str = "sccache"
    is_manual: bool = False
    is_cooling: bool = False

    @property
    def is_stale(self) -> bool:
        """Whether the hold has reached the stale limit."""
        return self.age >= LIMIT

    @property
    def is_silent(self) -> bool:
        """Whether a managed cache's stale hold opens no recovery."""
        return self.mode == "sccache" and (self.is_manual or self.is_cooling)

    def reading(self) -> StarvationReading:
        """Build the reading: live work, a retained token and a waiter."""
        return StarvationReading(
            has_detached_work=self.mode == "sccache",
            policy="manual" if self.is_manual else "starved",
            cooling=2.0 if self.is_cooling else 0.0,
            now=1.0,
            counts=retained_counts(cached_moving=3),
            fault_kind="live_work",
            zero_visible_roots=False,
            drain_age=self.age,
        )


# The limit's neighbours are named so that every run tries the boundary.
AGES = st.one_of(
    st.sampled_from([0.0, LIMIT - 0.001, LIMIT, LIMIT + 0.001]),
    st.floats(min_value=0.0, max_value=LIMIT * 4, allow_nan=False),
)
TICKS = st.builds(
    Tick,
    age=AGES,
    mode=st.sampled_from(sorted(MODES)),
    is_manual=st.booleans(),
    is_cooling=st.booleans(),
)


def _warned(ticks: list[Tick]) -> list[bool]:
    """Feed the ticks to one clock and say which of them wrote a warning."""
    clock = RetainedDrainAge()
    warned: list[bool] = []
    with pytest.MonkeyPatch.context() as patcher:
        lines = capture_lines(patcher, recovery_guidance)
        for tick in ticks:
            before = len(lines)
            recovery_guidance.warn_if_stale(clock, tick.reading())
            warned.append(len(lines) > before)
    assert all(priority is Priority.WARNING for _, priority in lines), lines
    assert len(lines) == sum(warned), "a tick writes at most one line"
    return warned


def _runs(ticks: list[Tick]) -> list[list[int]]:
    """Group the positions of the stale ticks into their unbroken runs."""
    runs: list[list[int]] = [[]]
    for position, tick in enumerate(ticks):
        if tick.is_stale:
            runs[-1].append(position)
        else:
            runs.append([])
    return [run for run in runs if run]


@hp.given(ticks=st.lists(TICKS, max_size=12))
def test_each_stale_run_warns_once_at_its_first_silent_tick(
    ticks: list[Tick],
) -> None:
    """One warning per run, at the first tick that nothing else announces."""
    warned = _warned(ticks)
    expected = {
        next(position for position in run if ticks[position].is_silent)
        for run in _runs(ticks)
        if any(ticks[position].is_silent for position in run)
    }
    assert {i for i, wrote in enumerate(warned) if wrote} == expected, ticks


@hp.given(
    first=st.floats(min_value=LIMIT, max_value=LIMIT * 4),
    between=st.floats(min_value=0.0, max_value=LIMIT, exclude_max=True),
    second=st.floats(min_value=LIMIT, max_value=LIMIT * 4),
)
def test_a_run_that_ends_can_warn_again(
    first: float, between: float, second: float
) -> None:
    """Any reading below the limit separates two runs, however brief."""
    ticks = [Tick(age, is_manual=True) for age in (first, between, second)]
    assert _warned(ticks) == [True, False, True], ticks
