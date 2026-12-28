"""Stateful ownership checks for statistics-query tickets."""

import collections.abc as cabc
import sys
import typing as typ
from pathlib import Path

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, precondition, rule

import buildlimits.nonblocking_child as child_api
import buildlimits.outcome_ports as ports_api
from buildlimits.outcome_queries import SccacheStatistics


class _TrackedChild:
    """Record the child operations forwarded by the reaper."""

    def __init__(self) -> None:
        """Create an unfinished child with empty operation history."""
        self.result: child_api.ChildResult | None = None
        self.poll_times: list[float] = []
        self.cancel_count = 0

    def cancel(self) -> None:
        """Record one cancellation forwarded by the reaper."""
        self.cancel_count += 1


class _RecordingReaper(child_api.ChildReaper):
    """Provide unfinished children and record all calls made through the port."""

    def __init__(self) -> None:
        """Create an empty child and reaper operation history."""
        self.children: list[_TrackedChild] = []
        self.poll_times: list[float] = []
        self.cancelled: list[_TrackedChild] = []

    def start(
        self,
        argv: cabc.Sequence[str],
        env: cabc.Mapping[str, str],
        *,
        deadline: float,
    ) -> child_api.NonBlockingChild:
        """Return a tracked pending child without starting an OS process."""
        del argv, env, deadline
        child = _TrackedChild()
        self.children.append(child)
        return typ.cast("child_api.NonBlockingChild", child)

    def poll(self, now: float) -> None:
        """Record a reaper poll and forward it to its owned children."""
        self.poll_times.append(now)
        for child in self.children:
            if not child.cancel_count:
                child.poll_times.append(now)

    def cancel(self, child: child_api.NonBlockingChild) -> None:
        """Record and forward cancellation for the selected child."""
        tracked = typ.cast("_TrackedChild", child)
        self.cancelled.append(tracked)
        tracked.cancel()

    def observation(self) -> tuple[object, ...]:
        """Return externally visible effects for no-op transition checks."""
        return (
            tuple(self.poll_times),
            tuple(id(child) for child in self.children),
            tuple(id(child) for child in self.cancelled),
            tuple(tuple(child.poll_times) for child in self.children),
            tuple(child.cancel_count for child in self.children),
        )


class StatisticsTicketOwnershipMachine(RuleBasedStateMachine):
    """Check ticket ownership across starts, polls, closes and stale tickets."""

    def __init__(self) -> None:
        """Create an isolated adapter and exercise required ownership cases."""
        super().__init__()
        self.reaper = _RecordingReaper()
        self.statistics = SccacheStatistics(
            sys.executable,
            {"PATH": "/usr/bin"},
            Path("sccache.sock"),
            reaper=self.reaper,
        )
        self.active_ticket: ports_api.Ticket | None = None
        self.active_child: _TrackedChild | None = None
        self.stale_tickets: list[ports_api.Ticket] = []
        self.exercise_required_ownership_cases()

    def exercise_required_ownership_cases(self) -> None:
        """Reach both mismatch forms and stale use before generated steps."""
        self._start(10.0)
        ticket = self._active_ticket()
        for mismatch in ("serial", "deadline"):
            foreign = self._foreign_ticket(ticket, mismatch, delta=1)
            for operation in ("poll", "close"):
                self._reject_invalid_ticket(foreign, operation)
        self._close_active()
        stale = self.stale_tickets[0]
        for operation in ("poll", "close"):
            self._reject_invalid_ticket(stale, operation)
        self._start(20.0)
        self._reject_invalid_ticket(stale, "poll")
        self._close_active()

    def _active_ticket(self) -> ports_api.Ticket:
        """Return the model's active ticket after a rule precondition."""
        assert self.active_ticket is not None, "an active query has a ticket"
        return self.active_ticket

    def _start(self, now: float) -> None:
        """Start one query and pair its ticket with the reaper child."""
        previous_children = len(self.reaper.children)
        ticket = self.statistics.start(now)
        assert isinstance(ticket, ports_api.Ticket), "an idle adapter starts a query"
        assert len(self.reaper.children) == previous_children + 1, (
            "a successful start asks the reaper for exactly one child"
        )
        self.active_ticket = ticket
        self.active_child = self.reaper.children[-1]

    def _poll_active(self) -> None:
        """Poll the current owner and check the reaper forwards the call."""
        ticket = self._active_ticket()
        child = self.active_child
        assert child is not None, "an active ticket owns a child"
        now = ticket.deadline - 0.1
        previous_polls = len(self.reaper.poll_times)
        previous_child_polls = len(child.poll_times)
        assert self.statistics.poll(ticket, now) == ports_api.Pending(), (
            "the owner sees a pending result from its unfinished child"
        )
        assert len(self.reaper.poll_times) == previous_polls + 1, (
            "only an owned ticket advances the reaper"
        )
        assert len(child.poll_times) == previous_child_polls + 1, (
            "the reaper advances the owned child"
        )

    def _close_active(self) -> None:
        """Close the owner once, then retain it as a stale ticket."""
        ticket = self._active_ticket()
        child = self.active_child
        assert child is not None, "an active ticket owns a child"
        previous_cancellations = child.cancel_count
        self.statistics.close(ticket)
        assert child.cancel_count == previous_cancellations + 1, (
            "closing the current unfinished ticket cancels its child"
        )
        assert self.reaper.cancelled[-1] is child, (
            "the owner is the child selected for cancellation"
        )
        self.stale_tickets.append(ticket)
        self.active_ticket = None
        self.active_child = None

    def _foreign_ticket(
        self, owner: ports_api.Ticket, mismatch: str, delta: int
    ) -> ports_api.Ticket:
        """Build a ticket that differs in exactly one ownership field."""
        if mismatch == "serial":
            return ports_api.Ticket(owner.serial + delta, owner.deadline)
        assert mismatch == "deadline", "the mismatch strategy names one ticket field"
        return ports_api.Ticket(owner.serial, owner.deadline + float(delta))

    def _reject_invalid_ticket(self, ticket: ports_api.Ticket, operation: str) -> None:
        """Reject an invalid ticket without reaper effects, then check its owner."""
        before = self.reaper.observation()
        if operation == "poll":
            result = self.statistics.poll(ticket, ticket.deadline - 0.1)
            assert result == ports_api.QueryFailure("read_error"), (
                "a foreign or stale ticket cannot read a query result"
            )
        else:
            assert operation == "close", "the operation strategy names poll or close"
            self.statistics.close(ticket)
        assert self.reaper.observation() == before, (
            "a foreign or stale ticket does not touch the reaper or any child"
        )
        if self.active_ticket is not None:
            self._poll_active()

    @precondition(lambda self: self.active_ticket is None)
    @rule(start_at=st.integers(min_value=0, max_value=1000))
    def start_query(self, start_at: int) -> None:
        """Start a new query after the previous owner was closed."""
        self._start(float(start_at))

    @precondition(lambda self: self.active_ticket is not None)
    @rule()
    def poll_active_owner(self) -> None:
        """Let the owner advance its pending query."""
        self._poll_active()

    @precondition(lambda self: self.active_ticket is not None)
    @rule()
    def close_active_owner(self) -> None:
        """Close the active owner and make its ticket stale."""
        self._close_active()

    @precondition(lambda self: self.active_ticket is not None)
    @rule(
        mismatch=st.sampled_from(("serial", "deadline")),
        operation=st.sampled_from(("poll", "close")),
        delta=st.integers(min_value=1, max_value=1000),
    )
    def reject_foreign_ticket(self, mismatch: str, operation: str, delta: int) -> None:
        """Exercise both ticket fields and operation types while one is active."""
        owner = self._active_ticket()
        self._reject_invalid_ticket(
            self._foreign_ticket(owner, mismatch, delta), operation
        )

    @precondition(lambda self: bool(self.stale_tickets))
    @rule(
        index=st.integers(min_value=0, max_value=10_000),
        operation=st.sampled_from(("poll", "close")),
    )
    def reject_stale_ticket(self, index: int, operation: str) -> None:
        """Reject a sampled closed ticket with no effects on any active query."""
        ticket = self.stale_tickets[index % len(self.stale_tickets)]
        self._reject_invalid_ticket(ticket, operation)

    def teardown(self) -> None:
        """Close the last owner so every example leaves no live query."""
        if self.active_ticket is not None:
            self._close_active()


TestStatisticsTicketOwnership = StatisticsTicketOwnershipMachine.TestCase
TestStatisticsTicketOwnership.settings = settings(
    max_examples=50,
    stateful_step_count=25,
    deadline=None,
    database=None,
)
