"""Choose which server-drain groups a reading of the cache's load releases.

A detached cache cannot say which group a visible compilation belongs to, so
the release decision attributes work by capacity: every cached group still
running or draining may own one compiler tree, and only work beyond that many
groups must belong to a group whose scope has already emptied. The rule is
pure and lives here rather than in the admission state machine, which keeps
``admission`` inside the repository's module-size ceiling and lets the
attribution policy be read on its own.

An uncached group never reaches the server, so it covers nothing. A cached
group that is draining is counted even though its own token returns without a
poll: its leader may have left a compilation running.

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


def releasable(groups: cabc.Iterable[Group], active_compiles: int) -> list[Group]:
    """Select the server-drain groups whose work no other owner covers.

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
    other_owners = sum(
        1
        for group in held
        if group.cached and group.state in {GroupState.RUNNING, GroupState.DRAINING}
    )
    unattributed = max(0, active_compiles - other_owners)
    return draining[: max(0, len(draining) - unattributed)]
