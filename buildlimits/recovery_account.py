"""The transaction's accounting phase: prove the stopped cache is empty.

The drain probe can return every server-drain token by attribution while the
cache service is still live, so the token count alone no longer proves that
the stop a recovery transaction issued has taken effect. This module owns the
strict stopped-and-empty accounting that must succeed before the transaction
clears its restart barrier. A live service is not a failed step: it is a
reason to keep waiting, and the reason is carried to the status document. A
manager transport fault is a failed step, so it spends an attempt and delays
the next read like every other bounded retry.

The phase is bound into :class:`buildlimits.cache_recovery.CacheRecovery` as a
method rather than defined there, so the stopped-empty proof lives beside the
check that performs it and the transaction's module stays inside the
repository's size ceiling. Every attribute it reads is declared by that class.
"""

import typing as typ

from buildlimits.cache_backend import (
    CacheError,
    LiveCacheWorkError,
    StoppedPopulatedCacheError,
    require_empty,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission_state import Counts
    from buildlimits.cache_backend import DetachedCacheBackend
    from buildlimits.cache_recovery import Phase
    from buildlimits.recovery_starvation import RetainedDrainAge


class AccountingPort(typ.Protocol):
    """What the accounting phase needs from the transaction.

    The protocol names the whole dependency surface of :func:`account`, so a
    reader sees every read and command without opening ``CacheRecovery``.
    """

    counts: cabc.Callable[[], Counts]
    drain_age: RetainedDrainAge

    def require_control(self) -> DetachedCacheBackend:
        """Require the active transaction's accounting port."""
        ...

    def expedite(self, now: float) -> None:
        """Make the next phase step due at ``now``."""
        ...

    def record_fault(self, fault: str | None) -> None:
        """Carry the last fault to status without spending an attempt."""
        ...

    def fail(self, now: float, fault: str) -> None:
        """Record one failed action and back off."""
        ...

    def advance(self, phase: Phase, now: float) -> None:
        """Record one successful action and move to the next phase."""
        ...


def account(machine: AccountingPort, now: float) -> None:
    """Advance the accounting phase by one observation.

    The token count may already be zero because the drain probe released every
    token by attribution. This step adds the proof the transaction still needs:
    the service must be verified stopped and empty before the barrier is
    cleared. A live or still-emptying service is a wait, not a failed step.

    Parameters
    ----------
    machine : AccountingPort
        The transaction whose phase, gauges, age and barrier are advanced.
    now : float
        Current monotonic time.
    """
    machine.expedite(now)
    server_drain = machine.counts().server_drain
    # Retire the age here: a new drain may land before the next idle tick.
    machine.drain_age.record(server_drain, now=now)
    if server_drain != 0:
        return
    try:
        require_empty(machine.require_control())
    except (LiveCacheWorkError, StoppedPopulatedCacheError) as error:
        # The service is live or still emptying: an ordinary wait, not a
        # failed read, so it neither spends an attempt nor delays the poll.
        machine.record_fault(ascii(str(error)[:400])[1:-1])
        return
    except CacheError as error:
        # A manager transport fault is a failed attempt: back off, count it,
        # and keep the reason visible in status.
        machine.fail(now, ascii(str(error)[:400])[1:-1])
        return
    machine.advance("restarting", now)
