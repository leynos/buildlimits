"""The stop's second deadline: how long visible roots may delay an automatic stop.

The zero-root proof gates the automatic stop, but a compile that hangs inside
the managed server keeps a root visible for ever, so the retained tokens would
never be recovered. Once no cached group is moving, a root still visible under
the held barrier serves no admitted client, because every group admitted since
the barrier was written composes without the server. This module owns the
clock that measures that, and the pure verdict that applies
``RECOVERY_ROOTS_GRACE_SECONDS`` to it. It was split from
:mod:`buildlimits.recovery_starvation`, which holds the constant and the
opening policy, to keep both modules inside the size ceiling.
"""

import dataclasses

from buildlimits.recovery_clock import RunSince
from buildlimits.recovery_starvation import RECOVERY_ROOTS_GRACE_SECONDS


@dataclasses.dataclass(slots=True)
class VisibleRootsGrace(RunSince):
    """Measure how long roots have stayed visible with nothing cached moving.

    The clock starts at the first stop attempt of an automatic transaction
    that finds no cached group moving and a root still visible. It restarts
    from nothing when the stop is blocked (a cached group moves again or the
    manager is faulted), when the roots clear, and when a transaction opens or
    ends, so a later transaction can never inherit an earlier one's start.

    Examples
    --------
    >>> grace = VisibleRootsGrace()
    >>> grace.record(is_visible=True, now=10.0)
    >>> grace.record(is_visible=True, now=25.0)
    >>> grace.elapsed(25.0)
    15.0
    >>> grace.record(is_visible=False, now=30.0)
    >>> grace.elapsed(30.0)
    0.0
    """

    def record(self, *, is_visible: bool, now: float) -> None:
        """Record one stop attempt's reading.

        Parameters
        ----------
        is_visible : bool
            Whether the attempt needed the zero-root proof and lacked it.
        now : float
            Current monotonic time.
        """
        self.record_run(is_running=bool(is_visible), now=now)


def roots_verdict(
    *, is_automatic: bool, zero_visible_roots: bool, waited: float
) -> str:
    """Decide whether the stop has the evidence about visible roots it needs.

    Only an automatic stop needs the zero-root proof; a manual request carries
    the operator's own evidence. Visible roots do not stop it for ever: once
    nothing cached has moved for ``RECOVERY_ROOTS_GRACE_SECONDS`` they serve
    no admitted client.

    Parameters
    ----------
    is_automatic : bool
        Whether the transaction was opened by the automatic policy.
    zero_visible_roots : bool
        Whether the probe established zero visible compiler roots.
    waited : float
        Seconds roots have stayed visible with nothing cached moving.

    Returns
    -------
    str
        ``exempt`` for a manual transaction, ``proven`` when no root is
        visible, ``deadline`` when the grace has passed, otherwise ``waiting``.

    Examples
    --------
    >>> roots_verdict(is_automatic=True, zero_visible_roots=False, waited=600.0)
    'deadline'
    """
    if not is_automatic:
        return "exempt"
    if zero_visible_roots:
        return "proven"
    return "deadline" if waited >= RECOVERY_ROOTS_GRACE_SECONDS else "waiting"


@dataclasses.dataclass(frozen=True, slots=True)
class RootsEvidence:
    """What one stop attempt knows about the compiler roots in the server.

    Attributes
    ----------
    is_automatic : bool
        Whether the transaction was opened by the automatic policy.
    is_zero : bool
        Whether the probe established zero visible compiler roots.
    is_visible : bool
        Whether the probe established that at least one root is visible. An
        unknown count is neither this nor the zero proof, so it never accrues
        grace and breaks a running clock.
    """

    is_automatic: bool
    is_zero: bool
    is_visible: bool


def stop_verdict(
    grace: VisibleRootsGrace, evidence: RootsEvidence, now: float
) -> tuple[str, float | None]:
    """Return the stop verdict and next grace start without changing the clock.

    Parameters
    ----------
    grace : VisibleRootsGrace
        The transaction's current clock. This value is not changed.
    evidence : RootsEvidence
        What the attempt knows about the roots.
    now : float
        Current monotonic time.

    Returns
    -------
    tuple[str, float | None]
        The :func:`roots_verdict` for this attempt and the start time the
        caller should store. The clock runs only while an automatic stop has
        established that roots are visible.
    """
    is_running = evidence.is_automatic and evidence.is_visible
    since = grace.since if is_running else None
    if is_running and since is None:
        since = now
    waited = 0.0 if since is None else now - since
    verdict = roots_verdict(
        is_automatic=evidence.is_automatic,
        zero_visible_roots=evidence.is_zero,
        waited=waited,
    )
    return verdict, since
