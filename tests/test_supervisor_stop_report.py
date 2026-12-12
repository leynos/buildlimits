"""A graceful stop that outlasts the drain timeout is reported, never killed."""

import dataclasses as dc
import typing as typ

import pytest
from graceful_stop_helpers import RecordingGroups, build_running

from buildlimits import supervisor_stop_report
from buildlimits.journal_priority import Priority

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.supervisor import Supervisor

DRAIN = 120.0


@dc.dataclass(slots=True)
class World:
    """A supervisor with one running group, a movable clock and its stop lines."""

    supervisor: Supervisor
    groups: RecordingGroups
    now: list[float]
    lines: list[tuple[Priority, str]]

    def tick_at(self, seconds: float) -> None:
        """Move the clock to ``seconds`` and run one supervisor tick."""
        self.now[0] = seconds
        self.supervisor._tick()

    def lines_at(self, priority: Priority) -> list[str]:
        """Return the stop lines written at ``priority``."""
        return [line for level, line in self.lines if level is priority]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> cabc.Iterator[World]:
    """Build a supervisor whose one running group never ends on its own."""
    now = [0.0]
    supervisor, groups = build_running(tmp_path, lambda: now[0])
    lines: list[tuple[Priority, str]] = []
    monkeypatch.setattr(
        supervisor_stop_report,
        "log",
        lambda message, *, priority=Priority.INFO, **_: lines.append((
            priority,
            message,
        )),
    )
    yield World(supervisor, groups, now, lines)
    supervisor.selector.close()


def _expected(label: str, seconds: int) -> str:
    """Word the line for the one running group that holds one token."""
    return (
        f"stop {label}: waiting {seconds}s for 1 running, 0 draining and 0 "
        "server-drain group(s) holding 1 token(s); see build-limits-status"
    )


def _begin_stop(world: World, *, is_graceful: bool = True) -> None:
    """Honour a graceful (SIGTERM) or immediate (SIGINT) stop at time zero."""
    if is_graceful:
        world.supervisor.request_graceful_stop()
    else:
        world.supervisor.request_stop()
    world.tick_at(0.0)


def test_a_stop_within_the_drain_timeout_is_reported_to_nobody(world: World) -> None:
    """A normal graceful stop is quiet until it outlasts the drain timeout."""
    _begin_stop(world)
    world.tick_at(DRAIN - 1)
    assert world.lines == [], "a stop inside the drain timeout writes no stop line"


def test_a_stop_past_the_drain_timeout_warns_with_counts_only(world: World) -> None:
    """The first line is a warning that names counts and points at status."""
    _begin_stop(world)
    world.tick_at(DRAIN)
    assert world.lines_at(Priority.WARNING) == [_expected("slow", 120)], (
        "one warning line states what the stop awaits"
    )
    assert world.lines_at(Priority.ERR) == [], "slow is not yet an error"


def test_the_report_repeats_on_the_interval_and_not_between(world: World) -> None:
    """Reports come once per interval, however often the loop ticks."""
    _begin_stop(world)
    for second in (DRAIN, DRAIN + 10, DRAIN + 59, DRAIN + 60, DRAIN + 61):
        world.tick_at(second)
    assert len(world.lines) == 2, "one report at the bound and one a minute later"


def test_a_stop_past_five_drain_timeouts_is_an_error(world: World) -> None:
    """The blocked report escalates to error priority."""
    _begin_stop(world)
    world.tick_at(5 * DRAIN)
    assert world.lines_at(Priority.ERR) == [_expected("blocked", 600)], (
        "the blocked report is an error naming counts"
    )


def test_a_blocked_stop_never_kills_the_group_it_waits_for(world: World) -> None:
    """The wait is loud, not bounded: nothing is terminated and nothing exits."""
    _begin_stop(world)
    for seconds in range(60, 3600, 60):
        world.tick_at(float(seconds))
    assert world.groups.terminated == [], "no group was cancelled by the wait"
    assert world.supervisor.exit_status is None, "the supervisor still waits"


def test_an_immediate_stop_is_watched_too(world: World) -> None:
    """SIGINT cancels groups, but a termination that stalls is reported alike."""
    _begin_stop(world, is_graceful=False)
    world.tick_at(DRAIN)
    assert len(world.lines_at(Priority.WARNING)) == 1, "the slow report applies"


def test_no_stop_means_no_report(world: World) -> None:
    """A supervisor that is not stopping writes no stop line, however long."""
    world.tick_at(10 * DRAIN)
    assert world.lines == [], "only a stop is ever reported"
