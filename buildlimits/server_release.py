"""Choose which server-drain groups a reading of the cache's load releases.

A detached cache cannot say which group a visible compilation belongs to, so
the release decision attributes work by capacity: each cached group that can
still own a compiler tree covers one, and only work beyond that many groups
must belong to a group whose scope has already emptied. The rule is pure and
lives here rather than in the admission state machine, which keeps
``admission`` inside the repository's module-size ceiling and lets the
attribution policy be read on its own.

An uncached group never reaches the server, so it covers nothing. A cached
group still running may own one tree. A cached group that is draining may own
one only while its ending may have orphaned work; a clean exit proves its
compilation finished, so it covers nothing and its own token returns as soon
as its scope empties.

Examples
--------
>>> from buildlimits.admission_state import Group, GroupState
>>> killed = Group("g1", 1, b"a", cached=True, state=GroupState.SERVER_DRAIN)
>>> running = Group("g2", 2, b"b", cached=True)
>>> releasable([killed, running], active_compiles=2)
[]
>>> [group.group_id for group in releasable([killed, running], 1)]
['g1']
"""

import typing as typ

from buildlimits.admission_state import GroupState

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission_state import Group


def _may_own(group: Group) -> bool:
    """Report whether a cached group can still own a visible compiler tree.

    Returns
    -------
    bool
        True for a cached running group, and for a cached draining group whose
        ending may have left work behind. A clean draining exit covers nothing.
    """
    if not group.cached:
        return False
    if group.state is GroupState.RUNNING:
        return True
    return group.state is GroupState.DRAINING and group.may_orphan_server_work


def owner_count(groups: cabc.Iterable[Group]) -> int:
    """Count the cached groups that can still own a visible compiler tree.

    Parameters
    ----------
    groups : Iterable[Group]
        Every group holding a token.

    Returns
    -------
    int
        The number of cached groups the release rule may count as owners.
    """
    return sum(1 for group in groups if _may_own(group))


def releasable(groups: cabc.Iterable[Group], active_compiles: int) -> list[Group]:
    """Select the server-drain groups one reading's capacity can spare.

    The server cannot attribute a visible tree to a group, so the rule compares
    the total visible work with the groups that may own it; it selects the
    oldest drain tokens only when the totals leave a surplus.

    Parameters
    ----------
    groups : Iterable[Group]
        Every group holding a token, in admission order.
    active_compiles : int
        Visible compiler trees in the detached cache, including work whose
        client has gone.

    Returns
    -------
    list[Group]
        The server-drain groups to release, oldest first.
    """
    held = list(groups)
    draining = [group for group in held if group.state is GroupState.SERVER_DRAIN]
    unattributed = max(0, active_compiles - owner_count(held))
    return draining[: max(0, len(draining) - unattributed)]
