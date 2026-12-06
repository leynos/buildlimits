"""Read operator guidance and root proofs from the drain state.

These predicates answer from :class:`buildlimits.server_drain.DrainState` and
the supervisor's recovery outlook. They neither probe the cache nor write
anything, so the status document and the recovery trigger can ask them without
touching a command's effect path. They live beside the command rather than
inside it so each module keeps one responsibility and a predictable size.
"""

import typing as typ

from buildlimits.drain_guidance import MANDATORY_ACTIONS, PENDING_LIVE_WORK_ACTION

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.server_drain import DrainState


def recovery_action(
    state: DrainState,
    *,
    is_pending: cabc.Callable[[], bool],
) -> str | None:
    """Return the guidance installed for the current drain state.

    A successful reading that leaves tokens held installs live-work guidance
    immediately, so status can name who must act before any retry has failed.
    A probe failure installs its guidance only once the retry budget is spent.
    Read live rather than stored, because whether the operator is needed
    changes while the fault stands: a live-work fault is the supervisor's to
    recover while its own recovery is pending, and the operator's once that
    cannot happen.

    Parameters
    ----------
    state : DrainState
        The drain probe's bookkeeping.
    is_pending : Callable[[], bool]
        Whether the supervisor's own recovery is due or under way.

    Returns
    -------
    str | None
        The guidance, or ``None`` when no guidance is installed.
    """
    if state.action_kind is None:
        return None
    if recovery_action_is_fallback(state, is_pending=is_pending):
        return PENDING_LIVE_WORK_ACTION
    return MANDATORY_ACTIONS[state.action_kind]


def recovery_action_is_fallback(
    state: DrainState,
    *,
    is_pending: cabc.Callable[[], bool],
) -> bool:
    """Whether the operator command is only a fallback for the supervisor.

    Parameters
    ----------
    state : DrainState
        The drain probe's bookkeeping.
    is_pending : Callable[[], bool]
        Whether the supervisor's own recovery is due or under way.

    Returns
    -------
    bool
        True only for a live-work fault whose automatic recovery is pending.
        A manager or stopped-populated fault, the manual policy and exhausted
        attempts all answer False.
    """
    return state.action_kind == "live_work" and is_pending()


def zero_visible_roots(state: DrainState) -> bool:
    """Whether the current live-work fault proved zero visible compiler roots.

    Parameters
    ----------
    state : DrainState
        The drain probe's bookkeeping.

    Returns
    -------
    bool
        True only for a live-work fault whose root count was established as
        zero. An unknown count and a manager fault both answer False, so the
        automatic trigger cannot act on an unproven reading.
    """
    return state.kind == "live_work" and state.fault_roots == 0


def roots_are_visible(state: DrainState) -> bool:
    """Whether the current live-work fault established a visible root.

    Parameters
    ----------
    state : DrainState
        The drain probe's bookkeeping.

    Returns
    -------
    bool
        True only for a live-work fault whose root count was established as
        positive; an unknown count answers False, as it does for the
        zero-root proof, so neither proof is ever guessed.
    """
    roots = state.fault_roots
    return state.kind == "live_work" and roots is not None and roots > 0
