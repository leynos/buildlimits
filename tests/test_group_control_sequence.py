"""Exercise the injected placement and recovery boundary as one lifecycle."""

import contextlib
import dataclasses as dc
import socket
import typing as typ

import pool_helpers
import pytest
from groups_helpers import FakeGroups
from request_helpers import crate_pending
from supervisor_helpers import supervisor

from buildlimits import group_drain, group_recovery, supervisor_placement
from buildlimits.admission import Group
from buildlimits.effects import Exit, Launch
from buildlimits.group_control import PlacementInputs, Population
from buildlimits.utc_text import utc_now

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits import groups, pending_request, protocol
    from buildlimits import supervisor as runtime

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
        self.observation = Population.UNKNOWN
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

    def population(self, group_id: str) -> Population:
        """Return only the independently scripted containment observation."""
        assert isinstance(self.placed, Receipt), "probe requires placement"
        assert self.placed.group_id == group_id, "probe the admitted scope only"
        return self.observation

    def advance(self, draining: cabc.Set[str]) -> list[str]:
        """Escalate and probe the fake receipt using production drain policy."""
        assert isinstance(self.placed, Receipt), "drain requires a placed group"
        return group_drain.advance(self, [self.placed], draining, self.now)

    def remove(self, group_id: str) -> None:
        """Record resource cleanup after the final observation."""
        assert self.observation is Population.EMPTY, "verified empty before cleanup"
        self.removed.append(group_id)


@contextlib.contextmanager
def _launched(
    supervisor: runtime.Supervisor,
    control: Control,
    *,
    cached: bool,
    connected: bool = True,
) -> cabc.Generator[pool_helpers.FakePool]:
    """Keep the request connection alive while the caller drives the lifecycle."""
    supervisor.groups = typ.cast("groups.Groups", control)
    pool = pool_helpers.attach_pool(supervisor)
    entry = crate_pending(1)
    supervisor.requests.pending[1] = entry
    supervisor.admission.groups["g1"] = Group("g1", 1, b"a", cached=cached)
    client, connection = socket.socketpair()
    with client, connection:
        entry.conn = connection if connected else None
        inputs = PlacementInputs(utc_now, lambda: None, control.cache_notice)
        supervisor_placement.launch(
            supervisor, Launch(1, "g1", cached), control, inputs
        )
        yield pool


@pytest.mark.parametrize("cached", [False, True], ids=["direct", "detached-cache"])
def test_placement_reply_release_exit_and_verified_empty(
    supervisor: runtime.Supervisor, monkeypatch: pytest.MonkeyPatch, cached: bool
) -> None:
    """A leader exit and unknown probes retain ownership through final cleanup."""
    control = Control()
    notify = supervisor.requests.notify

    def record_reply(request_id: int, reply: protocol.Reply) -> None:
        """Record the reply before invoking its production transport."""
        control.order.append("notify")
        notify(request_id, reply)

    monkeypatch.setattr(supervisor.requests, "notify", record_reply)
    with _launched(supervisor, control, cached=cached) as pool:
        assert control.order == ["cache_notice", "notify", "release"], (
            "notify the requester before release"
        )
        assert not pool.returned, "the running group still owns its token"
        assert isinstance(control.placed, Receipt), "placement returned a held receipt"
        if cached:
            supervisor._apply(supervisor.admission.cancel(1))
            deadline = control.placed.kill_at
            supervisor._apply(supervisor.admission.cancel(1))
            assert control.placed.kill_at == deadline, (
                "repeat cancellation retains deadline"
            )
        control.exits.append((control.placed, Exit(code=0)))
        group_recovery.reap_leaders(
            control, supervisor.admission, lambda _: None, supervisor._apply
        )
        group_recovery.reap_leaders(
            control, supervisor.admission, lambda _: None, supervisor._apply
        )
        assert control.order.count("terminate") == (2 if cached else 1), (
            "leader exit is consumed once after any repeated cancellation"
        )
        control.now = 1.0
        for observation in (Population.UNKNOWN, Population.POPULATED):
            control.observation = observation
            group_recovery.empty_groups(supervisor, lambda *_: None)
            assert not pool.returned, "no proof of emptiness yet"
        control.observation = Population.EMPTY
        group_recovery.empty_groups(supervisor, lambda *_: None)
        group_recovery.empty_groups(supervisor, lambda *_: None)
        assert control.removed == ["g1"], "scope resources close once"
        assert control.order.count("kill") == 1, "escalation is armed once"
        assert pool.returned == ([] if cached else [b"a"]), (
            "only direct work returns its token after scope drain"
        )
        if cached:
            assert "g1" in supervisor.admission.groups, (
                "detached work retains its token"
            )


@pytest.mark.parametrize("failure", ["place", "reply", "release"])
def test_failed_held_lifecycle_returns_ownership_once(
    supervisor: runtime.Supervisor, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """No compiler is released after placement, reply or release failure."""
    control = Control()
    if failure == "place":
        control.placed = None

    def fail_release(receipt: Receipt) -> bool:
        """Model the control contract's abandonment after release failure."""
        control.order.append("release-failed")
        control.abandon_held(receipt)
        return False

    if failure == "release":
        monkeypatch.setattr(control, "release", fail_release)
    with _launched(
        supervisor, control, cached=False, connected=failure != "reply"
    ) as pool:
        assert "release" not in control.order, (
            "a failed launch cannot release the child"
        )
        assert pool.returned == [b"a"], "failed held launch returns exactly one token"
        assert "g1" not in supervisor.admission.groups, (
            "failed launch clears the admission record"
        )
        assert control.abandoned == ([] if failure == "place" else ["g1"]), (
            "only a placed child needs abandonment"
        )
