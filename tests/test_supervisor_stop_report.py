"""A graceful stop that outlasts the drain timeout is reported, never killed."""

import dataclasses as dc
import types
import typing as typ
from unittest import mock

import pytest
from graceful_stop_helpers import RecordingGroups, build_running

from buildlimits import stop_report_policy, supervisor_polling
from buildlimits import supervisor as supervisor_app
from buildlimits.journal_priority import Priority
from buildlimits.stop_watch import StopStage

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
    events: list[tuple[str, dict[str, object]]]

    def write_log(self, message: str, **fields: object) -> None:
        """Capture one journal line with the priority selected by the caller."""
        priority = fields.get("priority", Priority.INFO)
        assert isinstance(priority, Priority), "the journal requires a typed priority"
        self.lines.append((priority, message))

    def event_fields(self, name: str) -> list[dict[str, object]]:
        """Return captured metric fields for one event name."""
        return [fields for event, fields in self.events if event == name]

    def progress_records(self) -> list[tuple[object, object]]:
        """Return the stage and elapsed seconds from each progress record."""
        return [
            (fields["stop_stage"], fields["stop_seconds"])
            for fields in self.event_fields("stop_progress")
        ]

    def failing_metric(
        self, event_to_fail: str, error: Exception
    ) -> cabc.Callable[..., bool]:
        """Return a metric writer that fails only for ``event_to_fail``."""
        original_emit = self.supervisor.metrics.emit

        def emit(event: str, **fields: object) -> bool:
            """Fail the selected event and delegate all other records."""
            if event == event_to_fail:
                raise error
            return original_emit(event, **fields)

        return emit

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
    events: list[tuple[str, dict[str, object]]] = []
    result = World(supervisor, groups, now, lines, events)
    supervisor.metrics = typ.cast(
        "typ.Any",
        types.SimpleNamespace(
            emit=lambda event, **fields: events.append((event, fields)) or True
        ),
    )

    def journal(message: str, **fields: object) -> None:
        """Record progress and failure diagnostics, excluding startup notices."""
        if message.startswith("stop "):
            result.write_log(message, **fields)

    monkeypatch.setattr(supervisor_app, "log", journal)
    yield result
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
    assert world.lines_at(Priority.WARNING) == [_expected("slow", 120)], "counts"
    assert world.lines_at(Priority.ERR) == [], "slow is not yet an error"


def test_the_report_repeats_on_the_interval_and_not_between(world: World) -> None:
    """Reports come once per interval, however often the loop ticks."""
    _begin_stop(world)
    written = {}
    for second in (DRAIN, DRAIN + 10, DRAIN + 59, DRAIN + 60, DRAIN + 61):
        world.tick_at(second)
        written[second - DRAIN] = len(world.lines)
    assert list(written.values()) == [1, 1, 1, 2, 2], "next one a minute later"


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


def test_each_report_is_also_a_stop_progress_record(world: World) -> None:
    """The structured record carries the stage and the elapsed seconds."""
    _begin_stop(world)
    world.tick_at(DRAIN)
    world.tick_at(5 * DRAIN)
    assert world.progress_records() == [("slow", DRAIN), ("blocked", 5 * DRAIN)], (
        "one record per report, in the stage the report named"
    )


def test_the_status_names_the_stage_of_the_stop(world: World) -> None:
    """The status reports none, draining, slow and blocked as the stop ages."""
    stages = [world.supervisor.status()["stop_stage"]]
    _begin_stop(world)
    for seconds in (DRAIN - 1, DRAIN, 5 * DRAIN):
        world.tick_at(seconds)
        stages.append(world.supervisor.status()["stop_stage"])
    assert stages == ["none", "draining", "slow", "blocked"], "the stage follows time"


def test_repeated_status_reads_leave_the_stop_report_due(world: World) -> None:
    """Repeated queries show a slow stage without consuming its report."""
    _begin_stop(world)
    world.now[0] = DRAIN

    before = dc.replace(world.supervisor.stop_watch)
    stages = [world.supervisor.status()["stop_stage"] for _ in range(3)]

    assert world.supervisor.stop_watch == before, "status leaves the watch unchanged"
    assert stages == ["slow"] * 3, "every read reflects the same due stage"
    assert world.lines == [], "a query does not write the report"
    assert not world.event_fields("stop_progress"), (
        "a query does not emit a progress metric"
    )
    assert world.supervisor.stop_watch.claim_due_stage(DRAIN) is StopStage.SLOW, (
        "a query does not advance the reporting schedule"
    )


@pytest.mark.parametrize(
    ("stop_stage", "expected"),
    [
        ("slow", "stop slow:"),
        ("blocked", "stop blocked:"),
        ("none", None),
        ("draining", None),
    ],
)
def test_the_status_text_names_each_reported_stop_stage(
    stop_stage: str, expected: str | None
) -> None:
    """Only slow and blocked stages lead the operator report."""
    from buildlimits.status_render import render

    text = render({"capacity": 1, "held": 1, "healthy": True, "stop_stage": stop_stage})
    lines = text.splitlines()
    if expected is None:
        assert not any(line.startswith("stop ") for line in lines), "no early stop line"
    else:
        assert lines[0].startswith(expected), "the stage leads"


def test_the_report_line_names_counts_without_identifiers() -> None:
    """The reporting boundary renders aggregate counts only."""
    from buildlimits.admission_state import Counts

    line = stop_report_policy.waiting_line(
        StopStage.BLOCKED, 650.0, Counts(0, 3, 0, 1, 2, 4, 0)
    )
    assert line == (
        "stop blocked: waiting 650s for 0 running, 1 draining and 2 server-drain "
        "group(s) holding 3 token(s); see build-limits-status"
    ), "domain wording contains aggregate counts only"


def test_diagnostic_write_failure_preserves_graceful_ownership(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken journal cannot cancel the work retained by a graceful stop."""
    failed_log = mock.Mock(side_effect=OSError("diagnostic unavailable"))
    monkeypatch.setattr(supervisor_app, "log", failed_log)
    _begin_stop(world)
    world.tick_at(DRAIN)
    failed_log.assert_called()
    assert not world.groups.terminated, "graceful stop preserves live work"
    assert world.supervisor.exit_status is None, "the supervisor remains active"


def test_queued_adapter_receives_stop_progress(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An adapter queued before a stop learns each stage while retaining patience."""
    from buildlimits.replies import Queued

    received = []
    world.supervisor.admission.queue.append(999)
    monkeypatch.setattr(
        world.supervisor.requests,
        "notify",
        lambda request, reply: received.append((request, reply)),
    )
    _begin_stop(world)
    world.tick_at(DRAIN)
    world.tick_at(5 * DRAIN)
    assert received == [
        (999, Queued(0, stage)) for stage in ("draining", "slow", "blocked")
    ], "each stage reaches the queued adapter in order"


def test_unaccounted_detached_work_remains_owned_while_stop_is_blocked(
    world: World,
) -> None:
    """A blocked stop reports retained detached work without returning its slot."""
    from buildlimits.admission_state import GroupState

    _begin_stop(world)
    group = next(iter(world.supervisor.admission.groups.values()))
    group.state = GroupState.SERVER_DRAIN
    # The fixture cache is stopped and empty. Withhold that proof for one tick.
    with mock.patch.object(supervisor_polling, "poll_services"):
        world.tick_at(5 * DRAIN)
    assert world.supervisor.admission.counts().held == 1, "keep the unaccounted slot"
    assert "1 server-drain" in world.lines_at(Priority.ERR)[0], (
        "report the retained drain"
    )
    assert not world.groups.terminated, "blocked stop must preserve ownership"


def test_failed_initial_diagnostic_preserves_ownership(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first graceful-stop line has the same isolation as periodic lines."""
    from unittest import mock

    from buildlimits import supervisor as supervisor_module

    monkeypatch.setattr(supervisor_module, "log", mock.Mock(side_effect=OSError))
    _begin_stop(world)
    assert world.groups.terminated == [], "a broken initial diagnostic cancels no group"
    assert world.supervisor.admission.closing, "the graceful stop still begins"


@pytest.mark.parametrize(
    ("elapsed", "expected"), [(DRAIN, "slow"), (5 * DRAIN, "blocked")]
)
def test_queue_updates_preserve_the_current_stop_stage(
    world: World, monkeypatch: pytest.MonkeyPatch, elapsed: float, expected: str
) -> None:
    """New arrivals and position changes retain the current stop stage."""
    from unittest import mock

    from buildlimits.effects import NotifyQueued
    from buildlimits.replies import Queued

    _begin_stop(world)
    world.tick_at(elapsed)
    notify = mock.Mock()
    monkeypatch.setattr(world.supervisor.requests, "notify", notify)
    world.supervisor._apply([NotifyQueued(10, 1), NotifyQueued(10, 0)])
    assert notify.call_count == 2, "both arrival and position updates are delivered"
    for position, invocation in zip((1, 0), notify.call_args_list, strict=True):
        assert invocation == mock.call(10, Queued(position, expected)), (
            "queue updates preserve the watch's current stage"
        )


def test_last_group_empties_on_blocked_tick(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Completing shutdown on a report boundary leaves the report unclaimed."""
    from buildlimits import group_recovery
    from buildlimits.effects import Exit

    _begin_stop(world)
    owner = world.supervisor
    owner._apply(owner.admission.leader_exited("g1", Exit(code=0)))

    def empty_last_group(supervisor: Supervisor) -> None:
        """Deliver the final empty notification during the tick."""
        supervisor._apply(supervisor.admission.group_emptied("g1"))

    monkeypatch.setattr(group_recovery, "empty_groups", empty_last_group)
    world.tick_at(5 * DRAIN)
    assert owner.exit_status == 0, "the last group completed shutdown"
    assert world.lines == [], "a stopped supervisor cannot still be waiting"
    assert not world.event_fields("stop_progress"), (
        "stop progress must not follow supervisor_stopped"
    )
    assert owner.stop_watch.claim_due_stage(5 * DRAIN) is StopStage.BLOCKED, (
        "the terminal tick must not consume the scheduled report"
    )


def test_drain_fault_does_not_starve_or_hide_stop_progress(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loop sees the original accounting fault even if reporting fails too."""
    from buildlimits import group_recovery

    _begin_stop(world)
    group = world.supervisor.admission.groups["g1"]
    fault = OSError("group state unavailable")
    monkeypatch.setattr(group_recovery, "empty_groups", mock.Mock(side_effect=fault))
    with pytest.raises(OSError, match="group state unavailable") as first:
        world.tick_at(DRAIN)
    assert first.value is fault, "the loop must see the drain error"
    assert world.lines_at(Priority.WARNING) == [_expected("slow", 120)], (
        "a repeated drain failure cannot starve the stop report"
    )

    monkeypatch.setattr(
        world.supervisor.metrics,
        "emit",
        world.failing_metric("stop_progress", KeyError("report unavailable")),
    )
    with pytest.raises(OSError, match="group state unavailable") as second:
        world.tick_at(5 * DRAIN)
    assert second.value is fault, "a reporting failure cannot replace a drain error"
    assert world.supervisor.admission.groups["g1"] is group, (
        "a failed drain retains the group and its token"
    )
    failure = world.event_fields("stop_progress_failed")[0]
    assert failure["stop_progress_reason"] == "publish", "the fault is categorized"
    assert failure["stop_progress_failure_count"] == 1, "the sink failure is counted"
    assert "report unavailable" not in str(world.lines + world.events), (
        "exception text is not emitted"
    )
