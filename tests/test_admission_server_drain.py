"""Tests for releasing server-drain tokens as the sccache server's load falls.

A cached group that ends abnormally may leave a compilation in the managed
server. Its token may return once the server's visible work no longer exceeds
what the cached groups still running or draining can own; an uncached group
never reaches the server, so it covers nothing.
"""

import pytest
from admission_drain_helpers import release_for

from buildlimits import server_release
from buildlimits.admission import Admission, CachePermission, GroupState, ReturnToken
from buildlimits.effects import Exit


def _cached_groups(count: int) -> Admission:
    """Admit ``count`` cached groups, g1 upwards, holding tokens a, b, c..."""
    admission = Admission(cached=True)
    for index in range(count):
        admission.submit(index + 1)
        admission.token_arrived(
            bytes([ord("a") + index]), cache_permitted=CachePermission.PERMITTED
        )
    return admission


def _kill(admission: Admission, *group_ids: str) -> None:
    """End groups by a signal and empty their scopes, into server drain."""
    for group_id in group_ids:
        admission.leader_exited(group_id, Exit(signal=9))
        admission.group_emptied(group_id)


def test_a_draining_token_returns_once_its_own_work_ends() -> None:
    """Other cached groups cover the server while one ended group's work runs.

    Three cached groups keep the server busy and g1 is killed. While the
    server shows four compiler trees, one of them must be g1's orphaned work,
    so its token stays held. When the server falls to three, every remaining
    tree fits within the three running groups and g1's token returns.
    """
    admission = _cached_groups(4)
    _kill(admission, "g1")
    assert not release_for(admission, active_compiles=4), (
        "g1's orphan is one of the four visible compilations"
    )
    assert release_for(admission, active_compiles=3) == [ReturnToken(b"a")], (
        "the three running groups can own every remaining compilation"
    )
    assert list(admission.groups) == ["g2", "g3", "g4"], (
        "the other groups keep their tokens"
    )


def test_the_release_is_exactly_the_selected_groups() -> None:
    """The command carries out the selection without choosing its own."""
    admission = _cached_groups(3)
    _kill(admission, "g1", "g2", "g3")
    selected = tuple(server_release.releasable(admission.groups.values(), 1))

    released = admission.release_drained(selected)

    tokens = [effect.token for effect in released if isinstance(effect, ReturnToken)]
    assert tokens == [group.token for group in selected], (
        "the release returns exactly the selected tokens, in order"
    )
    assert list(admission.groups) == ["g3"], "only the unselected group remains"


def test_server_drain_tokens_return_oldest_first_as_load_declines() -> None:
    """Each finished server compilation releases one token, oldest first."""
    admission = _cached_groups(3)
    _kill(admission, "g1", "g2", "g3")
    assert not release_for(admission, active_compiles=3), "all three are covered"
    assert release_for(admission, active_compiles=2) == [ReturnToken(b"a")], (
        "the oldest token returns first"
    )
    assert release_for(admission, active_compiles=1) == [ReturnToken(b"b")], (
        "the next oldest follows"
    )
    assert release_for(admission, active_compiles=0) == [ReturnToken(b"c")], (
        "the last returns when the server is idle"
    )


def test_several_server_drain_tokens_return_together() -> None:
    """A load that fell by several releases several tokens at once."""
    admission = _cached_groups(3)
    _kill(admission, "g1", "g2", "g3")
    assert release_for(admission, active_compiles=1) == [
        ReturnToken(b"a"),
        ReturnToken(b"b"),
    ], "two tokens return, oldest first, leaving one for the live compilation"
    assert list(admission.groups) == ["g3"], "the newest server-drain group remains"


def test_a_running_cached_group_covers_one_server_compilation() -> None:
    """A running group's own work explains one visible compiler tree.

    Its token is reserved for that work, so a second tree must belong to the
    ended group and keeps the draining token held.
    """
    admission = _cached_groups(2)
    _kill(admission, "g1")
    assert release_for(admission, active_compiles=1) == [ReturnToken(b"a")], (
        "g2's own compilation covers the only visible tree"
    )
    assert admission.groups["g2"].state is GroupState.RUNNING, "g2 keeps running"


def test_a_visible_compilation_beyond_the_running_groups_keeps_the_token() -> None:
    """Two trees for one running group leave the ended group's work uncovered."""
    admission = _cached_groups(2)
    _kill(admission, "g1")
    assert not release_for(admission, active_compiles=2), (
        "the second compilation may still be g1's orphan"
    )
    assert admission.cached_tokens_held() == 2, "both cached tokens remain held"


@pytest.mark.parametrize(
    ("active_compiles", "detail"),
    [
        (1, "the signalled group's token covers the tree its scope may hold"),
        (0, "no visible work leaves nothing for g1's token to cover"),
    ],
)
def test_a_signalled_draining_cached_group_covers_one_server_compilation(
    active_compiles: int, detail: str
) -> None:
    """A draining group that may have orphaned work covers one tree."""
    admission = _cached_groups(2)
    _kill(admission, "g1")
    admission.leader_exited("g2", Exit(signal=9))
    assert release_for(admission, active_compiles=active_compiles) == [
        ReturnToken(b"a")
    ], detail
    assert admission.groups["g2"].state is GroupState.DRAINING, (
        "g2 still waits for its scope to empty"
    )


def test_a_clean_draining_cached_group_covers_nothing() -> None:
    """A clean exit proves the draining group's compilation has finished."""
    admission = _cached_groups(2)
    _kill(admission, "g1")
    admission.leader_exited("g2", Exit(code=0))
    assert not release_for(admission, active_compiles=1), (
        "g2's clean exit cannot cover g1's visible orphan"
    )
    assert release_for(admission, active_compiles=0) == [ReturnToken(b"a")], (
        "an idle server releases the token"
    )
    assert admission.groups["g2"].state is GroupState.DRAINING, (
        "g2 still waits for its scope to empty"
    )


def test_an_uncached_group_never_covers_server_work() -> None:
    """A group composed without the cache cannot own a server compilation."""
    admission = Admission(cached=True)
    admission.submit(1)
    admission.token_arrived(b"a", cache_permitted=CachePermission.PERMITTED)
    admission.submit(2, cacheable=False)
    admission.token_arrived(b"b", cache_permitted=CachePermission.PERMITTED)
    _kill(admission, "g1")
    assert not release_for(admission, active_compiles=1), (
        "g2 never reached the server, so the visible tree is still g1's"
    )
    assert admission.groups["g2"].cached is False, "the neighbour is uncached"


def test_work_beyond_every_owner_keeps_every_token() -> None:
    """A visible compilation no cached group can own releases nothing.

    The server may also be serving work started outside this supervisor; the
    count cannot distinguish it, so the conservative answer is to keep every
    retained token.
    """
    admission = _cached_groups(3)
    _kill(admission, "g1", "g2")
    assert not release_for(admission, active_compiles=5), (
        "three owners cannot cover five visible compilations"
    )
    assert admission.cached_tokens_held() == 3, "all three cached tokens stay held"
