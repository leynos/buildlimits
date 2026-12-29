"""Exercise the injected placement and recovery boundary as one lifecycle."""

import contextlib
import dataclasses as dc
import socket
import typing as typ
from pathlib import Path

import pool_helpers
import pytest
from group_drain_helpers import advance_drain
from groups_helpers import FakeGroups
from request_helpers import crate_pending
from supervisor_helpers import supervisor

from buildlimits import (
    cgroups,
    group_drain,
    group_recovery,
    launch,
    supervisor_placement,
)
from buildlimits.admission import Admission, Effect, Group, GroupState
from buildlimits.config import SupervisorConfig
from buildlimits.effects import Exit, Launch, ReturnToken, Terminate
from buildlimits.group_control import PlacementInputs, Population
from buildlimits.groups import Groups
from buildlimits.utc_text import utc_now

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits import pending_request, protocol
    from buildlimits import supervisor as runtime
    from buildlimits.groups import Running
    from buildlimits.oom_rank import OomRanker
    from buildlimits.systemd import UserManager

__all__ = ["supervisor"]


@dc.dataclass(slots=True)
class Receipt:
    """The fake owns one held launch and its deadline, without OS handles."""

    group_id: str = "g1"
    kill_at: float | None = None
    exec_error: str | None = None


class Control:
    """Script effects and observations while admission alone owns the token."""

    def __init__(self) -> None:
        """Start with one held receipt and unknown containment."""
        self.placed: Receipt | None = Receipt()
        self.order: list[str] = []
        self.script = FakeGroups(order=self.order, placed=self.placed)
        self.close_children = self.script.close_children
        self.cache_notice = self.script.cache_notice
        self.observation = Population.POPULATED
        self.exits: list[tuple[Receipt, Exit]] = []
        self.now = 0.0
        self.removed: list[str] = []
        self.abandoned: list[str] = []

    def place(
        self, entry: pending_request.Pending, group_id: str, *, cached: bool
    ) -> Receipt | None:
        """Place the chosen receipt only when the scenario permits launch."""
        if self.placed is not None:
            self.script.place(entry, group_id, cached=cached)
        return self.placed

    def abandon_held(self, running: Receipt) -> None:
        """Consume the exact unreleased receipt once."""
        assert running is self.placed, "the current receipt must be abandoned"
        self.placed = None
        self.abandoned.append(running.group_id)

    def release(self, running: Receipt) -> bool:
        """Accept only the placed receipt for release."""
        assert running is self.placed and not self.abandoned, (
            "release only a live receipt"
        )
        self.script.release(running)
        return True

    def retry_termination(self, group_id: str) -> None:
        """Replay a missed cancellation only before the deadline is armed."""
        if self.placed is not None and self.placed.kill_at is None:
            self.terminate(group_id)

    def reap(self) -> list[tuple[Receipt, Exit]]:
        """Consume leader exits once without treating them as empty scopes."""
        result, self.exits = self.exits, []
        return result

    def terminate(self, group_id: str) -> None:
        """Request cancellation through the same deterministic drain policy."""
        assert isinstance(self.placed, Receipt), "cancellation requires a held receipt"
        group_drain.terminate(self, self.placed, self.now, 1.0)

    def signal_scope(self, group_id: str, *, force: bool) -> None:
        """Record termination separately from observations of emptiness."""
        self.order.append("kill" if force else "terminate")

    def record_population_check(
        self, query: cabc.Callable[[], Population]
    ) -> Population:
        """Execute the observation with no external metric sink."""
        return query()

    def population(self, group_id: str) -> Population:
        """Return only the independently scripted containment observation."""
        assert isinstance(self.placed, Receipt), "probe requires placement"
        assert self.placed.group_id == group_id, "probe the admitted scope only"
        return self.observation

    def signal_due_and_observe_empty(self, draining: cabc.Container[str]) -> list[str]:
        """Escalate and probe the fake receipt using production drain policy."""
        assert isinstance(self.placed, Receipt), "drain requires a placed group"
        return advance_drain(self, [self.placed], draining, self.now)

    def remove(self, group_id: str) -> None:
        """Record resource cleanup after the final observation."""
        assert self.observation is Population.EMPTY, "verified empty before cleanup"
        self.removed.append(group_id)


class Lifecycle:
    """Admission and ports for a scripted lifecycle without a supervisor."""

    def __init__(self, control: Control) -> None:
        """Keep only admission, requests and effects needed by one launch."""
        self.control = control
        self.admission = Admission()
        self.pending = {1: crate_pending(1)}
        self.returned: list[bytes] = []
        self.endings: list[object] = []

    def apply(self, effects: list[Effect]) -> None:
        """Serve token and termination effects without an event loop."""
        for effect in effects:
            match effect:
                case ReturnToken(token=token):
                    self.returned.append(token)
                case Terminate(group_id=group_id):
                    self.control.terminate(group_id)

    def launch_failed(self, group_id: str) -> None:
        """Return ownership using admission's production transition."""
        self.apply(self.admission.launch_failed(group_id))

    def notify(self, request_id: int, reply: protocol.Admitted) -> None:
        """Observe the reply without transport or selector resources."""
        self.control.order.append("notify")

    def empty(self) -> None:
        """Bind the same explicit drain ports that composition supplies."""
        ports = group_recovery.EmptyPorts(
            self.admission.groups.__getitem__,
            self.admission.group_emptied,
            self.apply,
            self.endings.append,
            lambda *_: None,
        )
        draining = {
            key
            for key, group in self.admission.groups.items()
            if group.state is GroupState.DRAINING
        }
        group_recovery.empty_groups(draining, self.control, ports)


@contextlib.contextmanager
def _launched(
    lifecycle: Lifecycle,
    control: Control,
    *,
    cached: bool,
    connected: bool = True,
) -> cabc.Generator[Lifecycle]:
    """Keep the request connection alive while the caller drives its ports."""
    entry = lifecycle.pending[1]
    lifecycle.admission.groups["g1"] = Group("g1", 1, b"a", cached=cached)
    client, connection = socket.socketpair()
    with client, connection:
        entry.conn = connection if connected else None
        ports = supervisor_placement.LaunchPorts(
            lifecycle.pending.__getitem__,
            lifecycle.notify,
            lambda: 0.0,
            lambda: "none",
            lambda _entry, gid: lifecycle.launch_failed(gid),
            lifecycle.launch_failed,
            lambda _entry, **_kw: None,
            lambda *_, **_kw: None,
        )
        inputs = PlacementInputs(utc_now, lambda: None, control.cache_notice)
        supervisor_placement.launch(ports, Launch(1, "g1", cached), control, inputs)
        yield lifecycle


@pytest.mark.parametrize("cached", [False, True], ids=["direct", "detached-cache"])
def test_placement_reply_release_exit_and_verified_empty(cached: bool) -> None:
    """A leader exit and unknown probes retain ownership through final cleanup."""
    control = Control()
    lifecycle = Lifecycle(control)
    with _launched(lifecycle, control, cached=cached) as pool:
        assert control.order == ["cache_notice", "notify", "release"], (
            "notify the requester before release"
        )
        assert not pool.returned, "the running group still owns its token"
        assert isinstance(control.placed, Receipt), "placement returned a held receipt"
        if cached:
            lifecycle.apply(lifecycle.admission.cancel(1))
            deadline = control.placed.kill_at
            lifecycle.apply(lifecycle.admission.cancel(1))
            assert control.placed.kill_at == deadline, (
                "repeat cancellation retains deadline"
            )
        control.exits.append((control.placed, Exit(code=0)))
        group_recovery.reap_leaders(
            control, lifecycle.admission, lambda _: None, lifecycle.apply
        )
        group_recovery.reap_leaders(
            control, lifecycle.admission, lambda _: None, lifecycle.apply
        )
        assert control.order.count("terminate") == (2 if cached else 1), (
            "leader exit is consumed once after any repeated cancellation"
        )
        control.now = 1.0
        for _ in range(2):
            control.observation = Population.POPULATED
            lifecycle.empty()
            assert not pool.returned, "no proof of emptiness yet"
        control.observation = Population.EMPTY
        lifecycle.empty()
        lifecycle.empty()
        assert control.removed == ["g1"], "scope resources close once"
        assert control.order.count("kill") == 1, "escalation is armed once"
        assert pool.returned == ([] if cached else [b"a"]), (
            "only direct work returns its token after scope drain"
        )
        if cached:
            assert "g1" in lifecycle.admission.groups, "detached work retains its token"


@pytest.mark.parametrize("failure", ["place", "reply"])
def test_failed_held_lifecycle_returns_ownership_once(failure: str) -> None:
    """No compiler is released after placement, reply or release failure."""
    control = Control()
    lifecycle = Lifecycle(control)
    if failure == "place":
        control.placed = None

    with _launched(
        lifecycle, control, cached=False, connected=failure != "reply"
    ) as pool:
        assert "release" not in control.order, (
            "a failed launch cannot release the child"
        )
        assert pool.returned == [b"a"], "failed held launch returns exactly one token"
        assert "g1" not in lifecycle.admission.groups, (
            "failed launch clears the admission record"
        )
        assert control.abandoned == ([] if failure == "place" else ["g1"]), (
            "only a placed child needs abandonment"
        )


@dc.dataclass(slots=True)
class _PlacementChild:
    """Record barrier operations without creating an operating-system child."""

    order: list[str]
    pid: int = 4_194_305
    errors: int | None = None
    release_fails: bool = False

    def release(self) -> None:
        """Record the first point at which the compiler could run."""
        self.order.append("release")
        if self.release_fails:
            raise OSError("barrier release failed")

    def abandon(self) -> str | None:
        """Record cleanup of a child that never reached compiler execution."""
        self.order.append("abandon")

    def close(self) -> None:
        """Close no descriptors because the fake owns none."""
        pass


class _PlacementManager:
    """Stand in for the user manager at the systemd start-scope boundary."""

    def __init__(self, order: list[str], *, fail: bool) -> None:
        """Record placement and optionally reject creation of its scope."""
        self.order = order
        self.fail = fail

    def start_scope(self, unit: str, pid: int, slice_unit: str) -> None:
        """Record the systemd request and optionally fail it."""
        del unit, pid, slice_unit
        self.order.append("place")
        if self.fail:
            raise OSError("scope creation failed")


class _NoopRanker:
    """Keep the placement test away from host OOM-control files."""

    def rank(self, pid: int, score: int, *, group_id: str) -> None:
        """Accept the held child without changing its host process score."""
        del pid, score, group_id


@dc.dataclass(frozen=True, slots=True)
class _PlacementScenario:
    """One placement result and its expected ownership sequence."""

    failure: bool
    connected: bool
    expected: tuple[str, ...]
    release_fails: bool = False


@pytest.mark.parametrize(
    "scenario",
    [
        _PlacementScenario(False, True, ("place", "release")),
        _PlacementScenario(False, False, ("place", "abandon_held", "abandon")),
        _PlacementScenario(True, True, ("place", "abandon")),
        _PlacementScenario(False, True, ("place", "release", "abandon"), True),
    ],
    ids=lambda scenario: (
        "abandon-failed-placement"
        if scenario.failure
        else "release-after-placement"
        if scenario.connected
        else "abandon-disconnected-request"
    ),
)
def test_real_groups_keep_placement_and_abandonment_order(
    supervisor: runtime.Supervisor,
    monkeypatch: pytest.MonkeyPatch,
    scenario: _PlacementScenario,
) -> None:
    """The placement workflow orders systemd, release and held cleanup."""
    order: list[str] = []
    manager = _PlacementManager(order, fail=scenario.failure)
    groups = Groups(
        SupervisorConfig(cache_mode="direct"),
        typ.cast("UserManager", manager),
        supervisor.selector,
        lambda: 0.0,
    )
    groups.slice_dir = Path("/scope")
    groups.oom_ranker = typ.cast("OomRanker", _NoopRanker())
    child = _PlacementChild(order, release_fails=scenario.release_fails)
    monkeypatch.setattr(launch, "spawn_held", lambda _spec: child)
    monkeypatch.setattr(cgroups, "wait_for_membership", lambda *_args: True)
    original_abandon = Groups.abandon_held

    def record_abandon_held(registry: Groups, running: object) -> None:
        """Mark the contract call before the registry stops the child."""
        order.append("abandon_held")
        original_abandon(registry, typ.cast("Running", running))

    monkeypatch.setattr(Groups, "abandon_held", record_abandon_held)
    supervisor.groups = groups
    pool = pool_helpers.attach_pool(supervisor)
    entry = crate_pending(1)
    supervisor.requests.pending[1] = entry
    supervisor.admission.groups["g1"] = Group("g1", 1, b"a", cached=False)
    client, connection = socket.socketpair()
    with client, connection:
        entry.conn = connection if scenario.connected else None
        supervisor._launch(1, "g1", cached=False)

    assert order == list(scenario.expected), (
        "the held child follows the selected lifecycle"
    )
    if any((scenario.failure, scenario.release_fails, not scenario.connected)):
        assert pool.returned == [b"a"], "failed ownership returns the direct token"
        assert "g1" not in groups.running, "failed barrier removes the registry entry"
    else:
        assert not pool.returned, "a released group owns its token"
