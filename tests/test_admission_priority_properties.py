"""Properties of bounded-bypass admission (issue #109).

The bound is checked against an oracle that reads only the arrival and
admission logs, never the core's own bypass counters, so a counter that drifts
cannot hide a violation.
"""

import collections.abc as cabc
import dataclasses as dc

import pytest
from hypothesis import find, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

import buildlimits.admission_selection as selection_module
from buildlimits.admission import (
    Admission,
    CachePermission,
    Launch,
    RequestToken,
    ReturnToken,
)
from buildlimits.admission_selection import Priority, choose
from buildlimits.effects import Effect, Exit

_PREFERRED = st.booleans()
_BOUNDS = st.integers(min_value=0, max_value=5)


@dc.dataclass(slots=True)
class _Entry:
    """One waiting request in the pure selection property."""

    request_id: int
    preferred: bool
    bypass: int


@st.composite
def _queues(draw: st.DrawFn) -> tuple[list[_Entry], int]:
    """Draw a bound and a queue whose counts respect it, as the core guarantees."""
    bound = draw(_BOUNDS)
    shapes = draw(
        st.lists(
            st.tuples(st.booleans(), st.integers(min_value=0, max_value=bound)),
            max_size=8,
        )
    )
    return [
        _Entry(index, preferred, bypass)
        for index, (preferred, bypass) in enumerate(shapes)
    ], bound


def _choose(entries: list[_Entry], bound: int) -> int:
    """Run the selection function over a drawn queue."""
    return choose(
        [entry.request_id for entry in entries],
        {entry.request_id for entry in entries if entry.preferred},
        {entry.request_id: entry.bypass for entry in entries},
        bound,
    )


@given(_queues())
def test_selection_is_the_head_unless_a_safe_promotion_exists(
    drawn: tuple[list[_Entry], int],
) -> None:
    """Choose the head, or the oldest preferred request behind fresh requests."""
    entries, bound = drawn
    index = _choose(entries, bound)

    if not entries:
        assert index == 0, "an empty queue selects the head position"
        return
    assert 0 <= index < len(entries), "the index names a waiting request"
    if index > 0:
        assert entries[index].preferred, "only a preferred request is promoted"
        assert not any(entry.preferred for entry in entries[:index]), (
            "the promoted request is the oldest preferred one"
        )
        assert all(entry.bypass < bound for entry in entries[:index]), (
            "every skipped request had a bypass left"
        )


@given(_queues())
def test_selection_is_fifo_with_no_bypass_allowed(
    drawn: tuple[list[_Entry], int],
) -> None:
    """A bound of zero never skips anyone."""
    entries, _ = drawn

    assert _choose(entries, 0) == 0, "zero bypass is first-in, first-out"


@given(_queues())
def test_selection_is_fifo_when_nobody_is_preferred(
    drawn: tuple[list[_Entry], int],
) -> None:
    """With no preferred request the head is always chosen."""
    entries, bound = drawn
    ordinary = [_Entry(e.request_id, False, e.bypass) for e in entries]

    assert _choose(ordinary, bound) == 0, "an all-ordinary queue is FIFO"


class PriorityMachine(RuleBasedStateMachine):
    """Drive admission with preferred and ordinary arrivals and cancellations."""

    CAPACITY = 2

    def __init__(self) -> None:
        """Start with a free pool and a drawn bypass bound."""
        super().__init__()
        self.bound = 2
        self.admission = Admission(
            priority=Priority(max_bypass=self.bound), capacity=self.CAPACITY
        )
        self.pool = [bytes([97 + index]) for index in range(self.CAPACITY)]
        self.token_requested = False
        self.next_request = 1
        self.arrival: dict[int, int] = {}
        self.admitted: list[int] = []
        self.running: list[str] = []

    def apply(self, effects: list[Effect]) -> None:
        """Carry out the effects the way the supervisor would."""
        for effect in effects:
            match effect:
                case Launch(request_id=request_id, group_id=group_id):
                    self.admitted.append(request_id)
                    self.running.append(group_id)
                case ReturnToken(token=token):
                    self.pool.append(token)
                case RequestToken():
                    self.token_requested = True
                case _:
                    pass

    @rule(preferred=_PREFERRED)
    def submit(self, *, preferred: bool) -> None:
        """Submit a request of a drawn class."""
        request_id = self.next_request
        self.next_request += 1
        self.arrival[request_id] = request_id
        self.apply(self.admission.submit(request_id, preferred=preferred))

    @rule()
    def deliver_token(self) -> None:
        """Supply a token when one was asked for and one is free."""
        if self.token_requested and self.pool:
            self.token_requested = False
            self.apply(
                self.admission.token_arrived(
                    self.pool.pop(0), cache_permitted=CachePermission.PERMITTED
                )
            )

    @rule()
    def finish_oldest_group(self) -> None:
        """End the oldest running group so its token returns."""
        if not self.running:
            return
        group_id = self.running.pop(0)
        self.apply(self.admission.leader_exited(group_id, Exit(code=0)))
        self.apply(self.admission.group_emptied(group_id))

    @rule(data=st.data())
    def cancel_a_waiting_request(self, data: st.DataObject) -> None:
        """Cancel one waiting request."""
        waiting = sorted(self.admission.queue)
        if waiting:
            request_id = data.draw(st.sampled_from(waiting))
            self.apply(self.admission.cancel(request_id))

    @invariant()
    def nobody_is_bypassed_more_than_the_bound(self) -> None:
        """No waiting request has been overtaken by more than K later arrivals.

        The count is derived from the logs: a later arrival that was admitted
        while this request was still waiting.
        """
        for waiting in self.admission.queue:
            overtakers = [
                other
                for other in self.admitted
                if self.arrival[other] > self.arrival[waiting]
            ]
            assert len(overtakers) <= self.bound, (
                f"request {waiting} was overtaken by {len(overtakers)} later "
                f"requests; the bound is {self.bound}"
            )

    @invariant()
    def priority_state_belongs_to_waiting_requests(self) -> None:
        """Only waiting requests carry a marker or a count."""
        waiting = set(self.admission.queue)
        assert self.admission.priority.preferred <= waiting, (
            "markers belong to the queue"
        )
        assert set(self.admission.priority.bypass) <= waiting, (
            "counts belong to the queue"
        )

    @invariant()
    def tokens_are_conserved(self) -> None:
        """Check that selection changes who takes a token, never how many exist."""
        held = [group.token for group in self.admission.groups.values()]
        assert len(held) + len(self.pool) == self.CAPACITY, (
            "every token is either held or in the pool"
        )
        assert len(set(held)) == len(held), "no token is held twice"


TestPriorityMachine = PriorityMachine.TestCase
TestPriorityMachine.settings = settings(
    max_examples=300, stateful_step_count=50, deadline=None
)


def test_generated_arrivals_can_promote_a_later_request() -> None:
    """Check that the machine's generator can exercise a real promotion."""
    ordinary, gating = find(
        st.tuples(_PREFERRED, _PREFERRED),
        lambda pair: not pair[0] and pair[1],
    )
    machine = PriorityMachine()
    machine.submit(preferred=ordinary)
    machine.submit(preferred=gating)
    first, second = machine.arrival

    machine.deliver_token()

    assert machine.admitted == [second], "the later preferred request launched"
    assert list(machine.admission.queue) == [first], "the ordinary request still waits"


def _launch_order(admission: Admission, tokens: int) -> list[int]:
    """Deliver one token per request and return the requests in launch order."""
    return [
        effect.request_id
        for index in range(tokens)
        for effect in admission.token_arrived(
            bytes([index]), cache_permitted=CachePermission.PERMITTED
        )
        if isinstance(effect, Launch)
    ]


@given(st.data())
def test_zero_bypass_admits_in_arrival_order(data: st.DataObject) -> None:
    """With the switch off the admission order is the arrival order."""
    flags = data.draw(st.lists(st.booleans(), min_size=1, max_size=12))
    admission = Admission(priority=Priority(max_bypass=0))
    for request_id, preferred in enumerate(flags):
        admission.submit(request_id, preferred=preferred)

    order = _launch_order(admission, len(flags))

    assert order == list(range(len(flags))), "FIFO is preserved when the bound is zero"


@given(st.data())
def test_every_request_is_admitted_within_its_position_plus_the_bound(
    data: st.DataObject,
) -> None:
    """A request waits for the requests ahead of it plus at most K more."""
    bound = data.draw(_BOUNDS)
    flags = data.draw(st.lists(st.booleans(), min_size=1, max_size=12))
    admission = Admission(priority=Priority(max_bypass=bound))
    for request_id, preferred in enumerate(flags):
        admission.submit(request_id, preferred=preferred)

    order = _launch_order(admission, len(flags))

    for request_id in range(len(flags)):
        assert order.index(request_id) <= request_id + bound, (
            f"request {request_id} waited for more than its position plus {bound}"
        )


def _unbounded_choose(
    queue: cabc.Sequence[int],
    preferred: cabc.Set[int],
    bypass: cabc.Mapping[int, int],
    max_bypass: int,
) -> int:
    """Promote the oldest preferred request whatever its victims' counts are."""
    del bypass, max_bypass
    return next((i for i, rid in enumerate(queue) if rid in preferred), 0)


def test_the_oracle_rejects_a_selection_that_ignores_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Seeded fault: without the guard, the log-derived oracle must fail."""
    monkeypatch.setattr(selection_module, "choose", _unbounded_choose)

    # Give the faulty selector a specific witness. Searching for one repeats
    # the randomized state-machine test and makes this control load-sensitive.
    machine = PriorityMachine()
    machine.submit(preferred=False)
    for _ in range(machine.bound):
        machine.submit(preferred=True)
        machine.deliver_token()
        machine.nobody_is_bypassed_more_than_the_bound()
        machine.finish_oldest_group()

    machine.submit(preferred=True)
    machine.deliver_token()
    with pytest.raises(AssertionError, match="overtaken by"):
        machine.nobody_is_bypassed_more_than_the_bound()
