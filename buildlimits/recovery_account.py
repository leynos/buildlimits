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
)

if typ.TYPE_CHECKING:
    from buildlimits.cache_recovery import CacheRecovery


def account(machine: CacheRecovery, now: float) -> None:
    """Advance the accounting phase by one observation.

    The token count may already be zero because the drain probe released every
    token by attribution. This step adds the proof the transaction still needs:
    the service must be verified stopped and empty before the barrier is
    cleared. A live or still-emptying service is a wait, not a failed step.

    Parameters
    ----------
    machine : CacheRecovery
        The transaction whose phase, gauges, age and barrier are advanced.
    now : float
        Current monotonic time.
    """
    machine._next_action = now
    server_drain = machine.counts().server_drain
    # Retire the age here: a new drain may land before the next idle tick.
    machine._drain_age.observe(server_drain, now=now)
    if server_drain != 0:
        return
    try:
        machine.cache.accounted_drain()
    except (LiveCacheWorkError, StoppedPopulatedCacheError) as error:
        # The service is live or still emptying: an ordinary wait, not a
        # failed read, so it neither spends an attempt nor delays the poll.
        machine._last_fault = ascii(str(error)[:400])[1:-1]
        return
    except CacheError as error:
        # A manager transport fault is a failed attempt: back off, count it,
        # and keep the reason visible in status.
        machine._fail(now, ascii(str(error)[:400])[1:-1])
        return
    machine._advance("restarting", now)
