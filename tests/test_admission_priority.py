"""Bounded-bypass admission of preferred requests (issue #109).

A preferred request is served ahead of older ordinary ones, but no request is
passed over more than ``max_bypass`` times. With the default of zero the queue
is first-in, first-out, which is what every host runs until the switch is on.
"""

import collections.abc as cabc
import typing as typ

import pytest

from buildlimits.admission import (
    Admission,
    CachePermission,
    Launch,
    NotifyQueued,
    RequestToken,
    ReturnToken,
)
from buildlimits.admission_selection import Priority

if typ.TYPE_CHECKING:
    from buildlimits.effects import Effect


def _admitted(admission: Admission, tokens: int) -> list[int]:
    """Deliver tokens one at a time and return the requests they launched."""
    order: list[int] = []
    for index in range(tokens):
        effects = admission.token_arrived(
            bytes([97 + index]), cache_permitted=CachePermission.PERMITTED
        )
        order.extend(
            effect.request_id for effect in effects if isinstance(effect, Launch)
        )
    return order


def _submit_all(
    admission: Admission, requests: cabc.Sequence[tuple[int, bool]]
) -> list[Effect]:
    """Submit ``(request_id, preferred)`` pairs in order."""
    effects: list[Effect] = []
    for request_id, preferred in requests:
        effects += admission.submit(request_id, preferred=preferred)
    return effects


def _order(max_bypass: int, requests: cabc.Sequence[tuple[int, bool]]) -> list[int]:
    """Admit every request through one token each and return the launch order."""
    admission = Admission(priority=Priority(max_bypass=max_bypass))
    _submit_all(admission, requests)
    return _admitted(admission, len(requests))


@pytest.mark.parametrize(
    ("max_bypass", "requests", "expected"),
    [
        pytest.param(
            0,
            [(1, False), (2, False), (3, True)],
            [1, 2, 3],
            id="default-is-fifo",
        ),
        pytest.param(
            4,
            [(1, False), (2, False), (3, True), (4, True)],
            [3, 4, 1, 2],
            id="preferred-go-first-in-arrival-order",
        ),
        pytest.param(
            1,
            [(1, True), (2, False), (3, True)],
            [1, 3, 2],
            id="head-is-not-a-bypass",
        ),
        pytest.param(
            2,
            [(1, False), (2, True), (3, True), (4, True), (5, True)],
            [2, 3, 1, 4, 5],
            id="passed-twice-then-blocks-promotion",
        ),
        pytest.param(
            1,
            [(1, False), (2, False), (3, True), (4, True)],
            [3, 1, 2, 4],
            id="exhausted-requests-restore-fifo",
        ),
    ],
)
def test_admission_order(
    max_bypass: int, requests: list[tuple[int, bool]], expected: list[int]
) -> None:
    """A request is passed over at most ``max_bypass`` times, in arrival order."""
    assert _order(max_bypass, requests) == expected, "bounded-bypass order"


def _cancel_waiting(admission: Admission) -> None:
    """Cancel the preferred request, leaving the other waiting."""
    admission.cancel(2)


@pytest.mark.parametrize(
    "drop", [_cancel_waiting, Admission.health_failed, Admission.begin_closing]
)
def test_priority_state_never_outlives_the_queue(
    drop: cabc.Callable[[Admission], object],
) -> None:
    """Cancelling or refusing a request leaves no stale marker or count."""
    admission = Admission(priority=Priority(max_bypass=3))
    _submit_all(admission, [(1, False), (2, True)])

    drop(admission)

    state = admission.priority
    assert (state.preferred | set(state.bypass)) <= set(admission.queue), (
        "only waiting requests have priority state"
    )


def test_a_promotion_renumbers_only_what_it_skipped() -> None:
    """Queue positions are told to every waiting request after a promotion."""
    admission = Admission(priority=Priority(max_bypass=2))
    _submit_all(admission, [(1, False), (2, False), (3, True)])

    effects = admission.token_arrived(b"a", cache_permitted=CachePermission.PERMITTED)

    assert effects[0] == Launch(3, "g1", cached=False), "the preferred request launches"
    assert NotifyQueued(1, 0) in effects, "request 1 is still first in line"
    assert NotifyQueued(2, 1) in effects, "request 2 is still second in line"
    assert effects[-1] == RequestToken(), "the remaining queue asks for a token"


@pytest.mark.parametrize("cached", [True, False])
def test_promotion_never_changes_composition_or_accounting(*, cached: bool) -> None:
    """A promoted group is composed by ``cached`` alone and holds one token."""
    admission = Admission(cached=cached, priority=Priority(max_bypass=2))
    _submit_all(admission, [(1, False), (2, True)])

    effects = admission.token_arrived(b"a", cache_permitted=CachePermission.PERMITTED)

    assert effects[0] == Launch(2, "g1", cached=cached), (
        "composition is decided by the cache state, never by the priority"
    )
    assert admission.tokens_held() == 1, "the promoted group holds exactly one token"
    assert admission.groups["g1"].token == b"a", "and it is the token that arrived"


def test_a_promoted_uncacheable_request_stays_uncached() -> None:
    """Preference cannot make a rustdoc-style request cached."""
    admission = Admission(cached=True, priority=Priority(max_bypass=2))
    admission.submit(1)
    admission.submit(2, cacheable=False, preferred=True)

    assert admission.token_arrived(b"a", cache_permitted=CachePermission.PERMITTED)[
        0
    ] == Launch(2, "g1", cached=False), (
        "an uncacheable request composes without the cache"
    )


def test_the_token_returns_when_nothing_waits_or_closing() -> None:
    """Priority does not change the pool-facing cases."""
    admission = Admission(priority=Priority(max_bypass=2))
    assert admission.token_arrived(b"a", cache_permitted=CachePermission.PERMITTED) == [
        ReturnToken(b"a")
    ], "no request, no group"
