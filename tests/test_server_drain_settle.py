"""A server-drain token returns only on a surplus that holds, not on one sample.

Issue #104: a running cached group is credited with one compiler tree before
its compile is visible, so a single reading taken while its request waits to
spawn can attribute a killed group's orphan to it and return the killed
group's token for good. These tests drive the production drain command with a
hand clock and a scripted server, one poll per simulated second.
"""

import typing as typ

import pytest
from hypothesis import given
from hypothesis import strategies as st
from test_server_watch import FakeServer, _watch

from buildlimits import drain_status, server_release
from buildlimits.admission import Admission, CachePermission, GroupState, ReturnToken
from buildlimits.cache_backend import CacheError, StoppedPopulatedCacheError
from buildlimits.effects import Exit
from buildlimits.sccache import SccacheError

if typ.TYPE_CHECKING:
    from buildlimits.admission import Effect
    from buildlimits.server_watch import ServerWatch


class _Scene(typ.NamedTuple):
    """A watch, its scripted server and the clock both read."""

    watch: ServerWatch
    server: FakeServer
    admission: Admission
    now: list[float]


def _admitted_through_the_cache(count: int) -> Admission:
    """Admit ``count`` cached groups, holding tokens ``a``, ``b`` and so on."""
    admission = Admission(cached=True)
    for index in range(count):
        admission.submit(index + 1, cacheable=True)
        admission.token_arrived(
            bytes([ord("a") + index]), cache_permitted=CachePermission.PERMITTED
        )
    return admission


def _killed_beside_a_runner() -> _Scene:
    """Admit g1 and g2 through the cache, then kill g1 into server drain.

    g2 stays running, so the capacity rule credits it with one tree whether or
    not its compile has spawned yet.
    """
    admission = _admitted_through_the_cache(2)
    admission.leader_exited("g1", Exit(signal=9))
    admission.group_emptied("g1")
    server = FakeServer(load=0)
    watch = _watch(server, admission)
    now = [0.0]
    watch.clock = lambda: now[0]
    return _Scene(watch, server, admission, now)


def _poll(scene: _Scene, *, at: float, load: int | CacheError) -> list[Effect]:
    """Take one drain reading of ``load`` visible trees at instant ``at``."""
    assert at >= scene.now[0], "the hand clock is monotonic"
    scene.now[0] = at
    scene.server.load = load
    return scene.watch.release_drained_tokens()


def test_one_owner_covered_reading_does_not_release_a_killed_group() -> None:
    """The orphan outlives a reading that its running neighbour seemed to cover.

    g1's orphan is the only visible tree while g2's request waits to spawn, so
    the first reading shows one tree and one owner. The next reading shows g2's
    compile as well. Both trees stay visible afterwards, so g1's token must
    never return.
    """
    scene = _killed_beside_a_runner()

    effects = _poll(scene, at=0.0, load=1)
    for second in range(1, 31):
        effects += _poll(scene, at=float(second), load=2)

    assert ReturnToken(b"a") not in effects, (
        "no reading sequence here shows the orphan's work ending"
    )
    assert scene.admission.groups["g1"].state is GroupState.SERVER_DRAIN, (
        "g1 still holds its token for the orphan"
    )
    assert scene.admission.tokens_held() == 2, "both slots stay covered"


def test_a_real_fall_returns_the_token_once_it_has_settled() -> None:
    """A surplus that holds for the settle period still returns the token.

    The orphan and g2's compile both finish at second 3. Every later reading
    shows no tree, so g1's token returns exactly when the surplus has held for
    the settle period, and never before it.
    """
    scene = _killed_beside_a_runner()
    for second in range(3):
        assert not _poll(scene, at=float(second), load=2), "both trees are visible"

    released_at = None
    for second in range(3, 3 + 20):
        if ReturnToken(b"a") in _poll(scene, at=float(second), load=0):
            released_at = second
            break

    assert released_at == 3 + server_release.RELEASE_SETTLE_SECONDS, (
        "the token returns on the first reading after the settle period"
    )
    assert list(scene.admission.groups) == ["g2"], "only g1's token returned"


def test_a_settling_surplus_releases_the_oldest_token_first() -> None:
    """Two trees beside three drained groups settle into g1's release alone."""
    admission = _admitted_through_the_cache(3)
    for group_id in ("g1", "g2", "g3"):
        admission.leader_exited(group_id, Exit(signal=9))
        admission.group_emptied(group_id)
    server = FakeServer(load=2)
    watch = _watch(server, admission)
    now = [0.0]
    watch.clock = lambda: now[0]
    scene = _Scene(watch, server, admission, now)

    effects: list[Effect] = []
    for second in range(int(server_release.RELEASE_SETTLE_SECONDS) + 1):
        effects += _poll(scene, at=float(second), load=2)

    assert ReturnToken(b"a") in effects, "the settled surplus returns the oldest token"
    assert ReturnToken(b"b") not in effects, "a surplus of one returns one token"
    assert list(admission.groups) == ["g2", "g3"], "the newer tokens stay held"


def test_a_verified_stopped_and_empty_cache_releases_at_once() -> None:
    """The strict stop proof needs no settle period: no request can start."""
    scene = _killed_beside_a_runner()
    scene.server.stopped = True

    assert ReturnToken(b"a") in _poll(scene, at=0.0, load=0), (
        "a stopped, empty server returns the drain token on its first reading"
    )


def test_a_failed_reading_restarts_the_settle_period() -> None:
    """An unknown load is not a low one, so the run of agreeing readings ends."""
    scene = _killed_beside_a_runner()
    assert not _poll(scene, at=0.0, load=0), "the surplus starts to settle"
    assert not _poll(scene, at=2.0, load=SccacheError("injected refusal")), (
        "an unreadable cache returns nothing"
    )

    restart = 40.0
    assert not _poll(scene, at=restart, load=0), (
        "the first reading after the fault starts a new settle period"
    )
    settled_at = restart + server_release.RELEASE_SETTLE_SECONDS
    assert ReturnToken(b"a") in _poll(scene, at=settled_at, load=0), (
        "the new period ends in a release"
    )


@given(gaps=st.lists(st.integers(min_value=1, max_value=60), min_size=1, max_size=12))
def test_failed_samples_break_every_settling_run(gaps: list[int]) -> None:
    """Time without a readable sample cannot count towards a later release."""
    scene = _killed_beside_a_runner()
    now = 0.0
    settle = server_release.RELEASE_SETTLE_SECONDS
    for gap in gaps:
        assert not _poll(scene, at=now, load=0), "each run needs a fresh baseline"
        now += settle
        assert not _poll(scene, at=now, load=SccacheError("unreadable")), (
            "a fault at the release boundary invalidates the run"
        )
        now += gap

    assert not _poll(scene, at=now, load=0), "the final gap earns no credit"
    assert ReturnToken(b"a") in _poll(scene, at=now + settle, load=0), (
        "a complete clean interval releases the token"
    )


def _sole_orphan() -> _Scene:
    """Finish the running neighbour before observing the orphan.

    Returns
    -------
    _Scene
        Only the killed group's drain token remains held.
    """
    scene = _killed_beside_a_runner()
    scene.admission.leader_exited("g2", Exit(code=0))
    scene.admission.group_emptied("g2")
    return scene


def test_a_settling_surplus_keeps_the_last_classification() -> None:
    """A settling token neither proves zero roots nor clears the live-work fault.

    A zero-root live-work fault would let the starvation trigger stop a cache
    that attribution is about to release from, so the settle period must not
    install one; clearing the standing fault would break the trigger's
    continuous live-work run.
    """
    scene = _sole_orphan()
    assert not _poll(scene, at=0.0, load=1), "g1's orphan is visible work"
    assert scene.watch.drain.kind == "live_work", "the visible orphan is live work"

    assert not _poll(scene, at=1.0, load=0), "the fall has not settled"
    assert scene.watch.drain.kind == "live_work", "the classification stands"
    assert not drain_status.zero_visible_roots(scene.watch.drain), (
        "a settling reading never proves zero roots"
    )

    assert not drain_status.roots_are_visible(scene.watch.drain), (
        "the old visible count cannot justify a deadline stop"
    )
    assert ReturnToken(b"a") in _poll(scene, at=6.0, load=0), "the fall settled"
    assert scene.watch.drain.fault is None, "the release clears the fault"


@pytest.mark.parametrize(
    "error", [SccacheError("query failed"), StoppedPopulatedCacheError("populated")]
)
def test_a_settling_reading_clears_a_recovered_query_fault(error: CacheError) -> None:
    """A successful reading ends a query fault even while its token still settles.

    Such a fault says the cache cannot be read; keeping it would report a
    failed drain check, and refuse ``build-limits-recover``, after the check
    has succeeded.
    """
    scene = _sole_orphan()
    assert not _poll(scene, at=0.0, load=error), "a failed check keeps the token"
    assert scene.watch.drain.kind not in {None, "live_work"}, "a query fault stands"

    assert not _poll(scene, at=1.0, load=0), "the fall has not settled"
    assert scene.watch.drain.kind is None, "the successful reading ends the fault"
    assert scene.watch.drain_fault is None, "status reports no failed check"


def test_one_zero_reading_before_an_orphan_appears_keeps_its_token() -> None:
    """A transient undercount cannot release a compiler that is still running."""
    scene = _sole_orphan()
    assert not _poll(scene, at=0.0, load=0), "the first zero needs confirmation"
    assert not _poll(scene, at=1.0, load=1), "the orphan still needs its token"
    assert scene.admission.tokens_held() == 1, "the sole drain remains covered"
