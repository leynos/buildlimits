"""Test admission transitions without host effects.

These examples exercise the domain state machine's queue, token and group
contracts. Driver and pool integration belongs to the supervisor suites.
"""

import ast
from pathlib import Path

import pytest
from admission_drain_helpers import release_for

import buildlimits.admission as admission_module
from buildlimits.admission import (
    Admission,
    CachePermission,
    Counts,
    GroupState,
    Launch,
    NotifyFinished,
    NotifyQueued,
    Refuse,
    RequestToken,
    ReturnToken,
    Shutdown,
    Terminate,
)
from buildlimits.effects import Exit


def test_a_request_waits_until_a_token_arrives() -> None:
    """Submitting asks the pool for a token; the token launches the request."""
    admission = Admission()
    assert admission.submit(1) == [
        NotifyQueued(1, 0),
        RequestToken(),
    ], "the first request queues and asks the pool for a token"
    assert admission.submit(2) == [NotifyQueued(2, 1)], "a second request only queues"
    effects = admission.token_arrived(b"a", cache_permitted=CachePermission.PERMITTED)
    launch, promotion, demand = effects
    assert launch == Launch(1, "g1", cached=False), "the token launches the leader"
    assert promotion == NotifyQueued(2, 0), "the remaining request moves to the front"
    assert demand == RequestToken(), "another token is requested for the queue"


def test_a_token_returns_only_when_the_group_is_empty() -> None:
    """A leader's exit terminates leftovers; only emptiness returns the token."""
    admission = Admission()
    admission.submit(1)
    admission.token_arrived(b"a", cache_permitted=CachePermission.PERMITTED)
    assert admission.leader_exited("g1", Exit(code=3)) == [Terminate("g1")], (
        "the leader's exit terminates any leftovers"
    )
    assert admission.tokens_held() == 1, "the token is held while the group drains"
    assert admission.group_emptied("g1") == [
        ReturnToken(b"a"),
        NotifyFinished(1, Exit(code=3)),
    ], "emptiness returns the token and reports the leader's exit"
    assert admission.tokens_held() == 0, "the token is released once emptied"


def test_a_token_arriving_for_nobody_goes_straight_back() -> None:
    """A token whose request was cancelled meanwhile is returned at once."""
    admission = Admission()
    admission.submit(1)
    admission.cancel(1)
    assert admission.token_arrived(b"a", cache_permitted=CachePermission.PERMITTED) == [
        ReturnToken(b"a")
    ], "a token for a cancelled request goes straight back"


def test_cancelling_a_running_group_terminates_it_and_keeps_the_token() -> None:
    """Cancellation holds the token until the killed group has drained."""
    admission = Admission()
    admission.submit(1)
    admission.token_arrived(b"a", cache_permitted=CachePermission.PERMITTED)
    assert admission.cancel(1) == [Terminate("g1")], (
        "cancelling a running group terminates it"
    )
    admission.leader_exited("g1", Exit(signal=15))
    assert admission.tokens_held() == 1, "the token is kept until the group drains"
    assert ReturnToken(b"a") in admission.group_emptied("g1"), (
        "the token comes back once the killed group has drained"
    )


def test_a_failed_launch_returns_its_token_and_refuses() -> None:
    """A compiler that never started gives its token back immediately."""
    admission = Admission()
    admission.submit(1)
    admission.token_arrived(b"a", cache_permitted=CachePermission.PERMITTED)
    assert admission.launch_failed("g1") == [
        ReturnToken(b"a"),
        Refuse(1, "launch-failed"),
    ], "a failed launch returns its token and refuses the request"


def test_rustdoc_is_never_cached() -> None:
    """A non-cacheable request runs directly even while caching is on."""
    admission = Admission(cached=True)
    admission.submit(1, cacheable=False)
    admission.submit(2)
    assert admission.token_arrived(b"a", cache_permitted=CachePermission.PERMITTED)[
        0
    ] == Launch(1, "g1", cached=False), (
        "rustdoc launches uncached even while caching is on"
    )
    assert admission.token_arrived(b"b", cache_permitted=CachePermission.PERMITTED)[
        0
    ] == Launch(2, "g2", cached=True), "a cacheable request still launches cached"


def test_an_uncached_launch_forgets_whether_it_was_cacheable() -> None:
    """Admission keeps nothing for a request once it has launched."""
    admission = Admission(cached=False)
    admission.submit(1)
    assert admission.token_arrived(b"a", cache_permitted=CachePermission.PERMITTED)[
        0
    ] == Launch(1, "g1", cached=False), (
        "a request launches uncached while caching is off"
    )
    assert not admission.cacheable, "a launched request leaves no cacheable entry"


def test_a_killed_cached_group_holds_its_token_for_the_server() -> None:
    """A cached group ended by a signal may leave a compilation in the server."""
    admission = Admission(cached=True)
    admission.submit(1)
    admission.token_arrived(b"a", cache_permitted=CachePermission.PERMITTED)
    admission.leader_exited("g1", Exit(signal=9))
    assert admission.group_emptied("g1") == [NotifyFinished(1, Exit(signal=9))], (
        "a killed cached group reports its leader's exit"
    )
    assert admission.groups["g1"].state is GroupState.SERVER_DRAIN, (
        "the group waits for the server compilation to drain"
    )
    assert not release_for(admission, active_compiles=1), (
        "the token stays held while the server is still active"
    )
    assert release_for(admission, active_compiles=0) == [ReturnToken(b"a")], (
        "the token returns once the server has no active compiles"
    )


def test_a_normally_ended_cached_group_returns_its_token_at_once() -> None:
    """A client that exited normally has received the server's reply."""
    admission = Admission(cached=True)
    admission.submit(1)
    admission.token_arrived(b"a", cache_permitted=CachePermission.PERMITTED)
    admission.leader_exited("g1", Exit(code=0))
    assert ReturnToken(b"a") in admission.group_emptied("g1"), (
        "a normally ended cached group returns its token at once"
    )


def test_health_failure_refuses_the_queue_and_drains_groups() -> None:
    """An unhealthy supervisor refuses waiting work and shuts down once drained."""
    admission = Admission()
    admission.submit(1)
    admission.submit(2)
    admission.token_arrived(b"a", cache_permitted=CachePermission.PERMITTED)
    effects = admission.health_failed()
    assert Refuse(2, "unhealthy") in effects, "the waiting request is refused"
    assert Terminate("g1") in effects, "the running group is terminated"
    assert Shutdown() not in effects, "shutdown waits for the group to drain"
    assert admission.submit(3) == [Refuse(3, "unhealthy")], (
        "a new submission is refused once unhealthy"
    )
    admission.leader_exited("g1", Exit(signal=15))
    assert Shutdown() in admission.group_emptied("g1"), (
        "shutdown follows once the last group has drained"
    )


_WIRE = frozenset({"protocol", "replies", "framing", "wire"})


@pytest.mark.parametrize(
    ("name", "forbidden"),
    [
        ("admission.py", _WIRE | {"requesters"}),
        ("effects.py", _WIRE | {"requesters"}),
        ("attributes.py", _WIRE | {"requesters"}),
        # The shell's placement code tracks requests but speaks no protocol.
        ("groups.py", _WIRE),
        # The recovery trigger is pure policy over one reading of the gauges.
        (
            "recovery_starvation.py",
            _WIRE | {"requesters", "recovery_barrier", "sccache", "systemd", "journal"},
        ),
    ],
)
def test_domain_modules_import_no_transport(
    name: str, forbidden: frozenset[str]
) -> None:
    """Domain policy depends on no wire, framing, reply or request module."""
    source_dir = Path(admission_module.__file__).parent
    tree = ast.parse((source_dir / name).read_text(encoding="utf-8"))
    imported = {
        node.module.removeprefix("buildlimits.")
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert not imported & forbidden, f"{name} imports {imported & forbidden}"


def test_counts_cover_all_group_states() -> None:
    """Held includes running, scope-draining and server-drain groups."""
    admission = Admission(cached=True, capacity=4)
    for request_id in range(3):
        admission.submit(request_id)
        admission.token_arrived(b"a", cache_permitted=CachePermission.PERMITTED)
    admission.groups["g2"].state = GroupState.DRAINING
    admission.groups["g3"].state = GroupState.SERVER_DRAIN
    admission.submit(4)
    counts = admission.counts()
    assert counts == Counts(1, 3, 1, 1, 1, 4, 2), "gauges measure each lifecycle state"


def test_unobserved_permission_preserves_a_healthy_waiter() -> None:
    """A missing permission sample returns the grant without consuming the request."""
    admission = Admission(cached=True)
    admission.submit(1)
    effects = admission.token_arrived(b"a", cache_permitted=CachePermission.UNOBSERVED)
    assert effects == [ReturnToken(b"a")], "unknown permission cannot authorize launch"
    assert list(admission.queue) == [1], "the healthy request retains its place"
    assert not admission.groups, "no group owns the returned grant"
    assert not admission.token_requested, "the outstanding grant was settled"
