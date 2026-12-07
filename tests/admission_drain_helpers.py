"""Drain-policy helpers shared by admission and server-watch tests.

The production command takes its selection from
:func:`buildlimits.server_drain.drain_decision`. Tests that drive admission
directly use :func:`release_for` to make the same selection before applying
it, so the capability rule lives in one place and the command only carries it
out. :func:`release_after_settle` drives a real watch through the settle period
a live release needs. The remaining helpers read the drain status predicates
through a real watch's explicit state, which is the same composition production
uses.
"""

import typing as typ

from buildlimits import drain_status, server_release
from buildlimits.admission import ReturnToken
from buildlimits.drain_guidance import PENDING_LIVE_WORK_ACTION

if typ.TYPE_CHECKING:
    from buildlimits.admission import Admission, Effect
    from buildlimits.server_watch import ServerWatch


def release_for(admission: Admission, active_compiles: int) -> list[Effect]:
    """Release the groups the capacity rule selects for one reading.

    Parameters
    ----------
    admission : Admission
        The admission ledger to read and release from.
    active_compiles : int
        Visible compiler trees in the detached cache.

    Returns
    -------
    list[Effect]
        The release's effects.
    """
    selected = server_release.releasable(admission.groups.values(), active_compiles)
    return admission.release_drained(selected)


def release_after_settle(watch: ServerWatch, *, at: float = 0.0) -> list[Effect]:
    """Poll a watch twice, the settle period apart, and return the second poll.

    A live reading never returns a token on its own (issue #104), so a test
    about what a live release does takes one reading to start the settle
    period and a second, once it has passed, to release. The watch's clock is
    replaced by a hand clock that starts at ``at``.

    Parameters
    ----------
    watch : ServerWatch
        The watch to poll; its server must report the same load both times.
    at : float
        The instant of the first reading.

    Returns
    -------
    list[Effect]
        The second poll's effects.

    Raises
    ------
    AssertionError
        If the first reading already returned a token.
    """
    now = [at]
    watch.clock = lambda: now[0]
    first = watch.release_drained_tokens()
    if any(isinstance(effect, ReturnToken) for effect in first):
        msg = "one live reading never returns a token"
        raise AssertionError(msg)
    now[0] = at + server_release.RELEASE_SETTLE_SECONDS
    return watch.release_drained_tokens()


def watch_guidance(watch: ServerWatch) -> tuple[str | None, bool]:
    """Read the guidance and fallback flag a watch currently installs.

    Parameters
    ----------
    watch : ServerWatch
        The watch whose drain state and recovery outlook are read.

    Returns
    -------
    tuple[str | None, bool]
        The guidance and whether it is only a fallback.
    """
    state = watch.drain
    is_pending = watch.automatic_recovery_pending
    return (
        drain_status.recovery_action(state, is_pending=is_pending),
        drain_status.recovery_action_is_fallback(state, is_pending=is_pending),
    )


def watch_recovery_action(watch: ServerWatch) -> str | None:
    """Read the operator guidance a watch's drain state currently installs.

    Parameters
    ----------
    watch : ServerWatch
        The watch whose journaled guidance is read.

    Returns
    -------
    str | None
        The guidance, or ``None`` when no guidance is installed.
    """
    return watch_guidance(watch)[0]


def watch_recovery_action_is_fallback(watch: ServerWatch) -> bool:
    """Whether a watch's operator command is only a recovery fallback.

    Parameters
    ----------
    watch : ServerWatch
        The watch whose guidance is classified.

    Returns
    -------
    bool
        Whether automatic recovery is pending for a live-work fault.
    """
    return watch_recovery_action(watch) == PENDING_LIVE_WORK_ACTION


def watch_zero_visible_roots(watch: ServerWatch) -> bool:
    """Whether a watch's drain state proved zero visible compiler roots.

    Parameters
    ----------
    watch : ServerWatch
        The watch whose root proof is read.

    Returns
    -------
    bool
        True only for a live-work fault with an established zero count.
    """
    return drain_status.zero_visible_roots(watch.drain)


def watch_roots_are_visible(watch: ServerWatch) -> bool:
    """Whether a watch's drain state established a visible compiler root.

    Parameters
    ----------
    watch : ServerWatch
        The watch whose root proof is read.

    Returns
    -------
    bool
        True only for a live-work fault with an established positive count.
    """
    return drain_status.roots_are_visible(watch.drain)
