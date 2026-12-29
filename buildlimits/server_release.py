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

A reading alone never returns a live server's token. A running owner is
credited with a tree before its own compile is visible, so one sample can
attribute a killed group's orphan to a neighbour whose request has not spawned
yet. :func:`settled` therefore returns a group only once every reading for
:data:`RELEASE_SETTLE_SECONDS` has selected it (issue #104).

Examples
--------
>>> from buildlimits.admission_state import Group, GroupState
>>> killed = Group("g1", 1, b"a", cached=True, state=GroupState.SERVER_DRAIN)
>>> running = Group("g2", 2, b"b", cached=True)
>>> releasable([killed, running], active_compiles=2)
[]
>>> [group.group_id for group in releasable([killed, running], 1)]
['g1']
>>> first = settled([killed], {}, now=10.0)
>>> first.releases, dict(first.since)
((), {'g1': 10.0})
>>> [group.group_id for group in settled([killed], first.since, now=15.0).releases]
['g1']
"""

import dataclasses as dc
import itertools
import typing as typ

from buildlimits.admission_state import GroupState

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission_state import Group
    from buildlimits.effects import GroupId

# A surplus must hold for this long before a live reading returns a token. The
# drain probe reads once a second, so a release needs every reading across five
# seconds to agree: long enough for a request accepted just before the first of
# them to spawn its compiler, short enough that a finished orphan still returns
# its token within seconds. It bounds the delay; it is not a proof of
# completion.
RELEASE_SETTLE_SECONDS = 5.0

# For each group still settling, when its unbroken run of selections began.
type SettleStarts = cabc.Mapping[GroupId, float]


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


@dc.dataclass(frozen=True, slots=True)
class Settlement:
    """Which selected groups a stable surplus returns now, and which still wait.

    Attributes
    ----------
    releases : tuple[Group, ...]
        The leading selected groups whose surplus has held for the settle
        period, oldest first.
    since : SettleStarts
        For every selected group not released, the instant from which every
        reading has selected it. A group the reading did not select is absent,
        so its next selection starts a new period.
    """

    releases: tuple[Group, ...]
    since: SettleStarts


def settled(
    selected: cabc.Sequence[Group],
    since: SettleStarts,
    *,
    now: float,
    settle: float = RELEASE_SETTLE_SECONDS,
) -> Settlement:
    """Return the selected groups whose surplus has held for ``settle`` seconds.

    Releases stay oldest first: a group still settling holds back every newer
    one behind it, for at most the settle period, since each selection is a
    prefix of the server-drain groups and a reading that drops an older group
    drops every newer one too.

    Parameters
    ----------
    selected : Sequence[Group]
        This reading's :func:`releasable` selection, oldest first.
    since : SettleStarts
        The previous settlement's ``since``.
    now : float
        The monotonic instant of this reading.
    settle : float
        How long a group must stay selected before it returns.

    Returns
    -------
    Settlement
        The groups to release now and the settle periods still running.
    """
    starts = {group.group_id: since.get(group.group_id, now) for group in selected}
    releases = tuple(
        itertools.takewhile(
            lambda group: now - starts[group.group_id] >= settle, selected
        )
    )
    released = {group.group_id for group in releases}
    waiting = {key: start for key, start in starts.items() if key not in released}
    return Settlement(releases, waiting)


class SettleTransition(typ.NamedTuple):
    """One aggregate settlement operation and its bounded reason."""

    operation: str
    count: int
    elapsed: float
    reason: str


class SettlementReport(typ.NamedTuple):
    """Prepared transitions independent of cache adapters."""

    current: int
    elapsed: float
    transitions: tuple[SettleTransition, ...]


def prepare_settlement(
    previous: SettleStarts,
    *,
    now: float,
    selection: Settlement | None = None,
    reason: str = "unselected",
) -> SettlementReport:
    """Compute transitions without emitting them or changing settlement state.

    Returns
    -------
    SettlementReport
        Aggregate operations and elapsed duration ready for committed reporting.
    """
    waiting = selection.since if selection else {}
    released = {group.group_id for group in selection.releases} if selection else set()
    ended = previous.keys() - waiting.keys()
    reset = ended - released
    completed = ended & released
    elapsed = max((now - previous[key] for key in completed), default=0.0)
    started = len(waiting.keys() - previous.keys())
    interrupted = max((now - previous[key] for key in reset), default=0.0)
    restart_reason = "failed" if selection is None else "unselected"
    transitions = (
        SettleTransition("settle_started", started, 0.0, "selected"),
        SettleTransition("settle_restarted", len(reset), interrupted, restart_reason),
    )
    if selection is not None:
        transitions += (
            SettleTransition("settle_released", len(completed), elapsed, reason),
        )
    return SettlementReport(len(waiting), elapsed, transitions)
