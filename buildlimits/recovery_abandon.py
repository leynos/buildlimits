"""Retire an automatic recovery whose retained work attribution returned.

An automatic transaction opens to recover a server-drain token the cache still
seemed to need. Attribution can return every retained token before the stop is
issued, and it also clears the live-work fault whose root count the stop would
wait on. The transaction then has nothing left to prove: waiting would strand
the restart barrier for ever, while stopping would interrupt a cache that no
longer owes a token. This module owns that decision and its retirement: clear
the barrier, ask the unit to start (a no-op while it still runs), release the
recovery hold, and finish the transaction.

The retirement lives here rather than in :mod:`buildlimits.cache_recovery`
so the transaction's module stays inside the repository's size ceiling. The
transaction owns the predicate that detects the lapsed premise; this module
owns what to do about it.
"""

import contextlib
import typing as typ

from buildlimits.cache_backend import CacheError
from buildlimits.journal import log
from buildlimits.recovery_reclaim import restart_fault

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission_state import Counts
    from buildlimits.cache_backend import DetachedCacheBackend
    from buildlimits.recovery_barrier import RecoveryBarrier
    from buildlimits.recovery_starvation import RetainedDrainAge


class RetirementPort(typ.Protocol):
    """What retiring a lapsed transaction needs from it."""

    counts: cabc.Callable[[], Counts]
    drain_age: RetainedDrainAge

    def require_control(self) -> DetachedCacheBackend:
        """Require control for the active transaction."""
        ...

    barrier: RecoveryBarrier

    def release_cache(self) -> None:
        """End the recovery hold and re-decide composition."""
        ...

    def record_fault(self, fault: str | None) -> None:
        """Carry the last fault to status without spending an attempt."""
        ...

    def fail(self, now: float, fault: str) -> None:
        """Record one failed action and back off."""
        ...

    def exhausted(self) -> bool:
        """Whether the failed attempts have reached the give-up limit."""
        ...

    def finish(self, now: float) -> None:
        """End the transaction, leaving the cooldown before another."""
        ...


def retire(machine: RetirementPort, now: float) -> None:
    """End the transaction without a stop and restore composition.

    Parameters
    ----------
    machine : RetirementPort
        The transaction whose premise lapsed.
    now : float
        Current monotonic time.
    """
    try:
        machine.barrier.clear()
        machine.require_control().start()
    except (OSError, CacheError) as error:
        machine.fail(now, restart_fault(error, machine.barrier))
        if machine.exhausted():
            # The drain ended even though the restart did not: retire its age,
            # or a new drain before the next idle tick would inherit it.
            machine.drain_age.record(0, now=now)
            machine.finish(now)
            return
        # A later stop must not run without the barrier. The transaction stays
        # open after a failed start, and a new drain can make it stop again.
        try:
            machine.barrier.write()
        except OSError as restore_error:
            machine.fail(now, f"cannot restore {machine.barrier.path}: {restore_error}")
        return
    machine.release_cache()
    # Retire the age here: a new drain may land before the next idle tick.
    machine.drain_age.record(0, now=now)
    machine.record_fault(None)
    with contextlib.suppress(OSError):
        log(
            "cache recovery: attribution returned every retained token; "
            "the cache was not stopped"
        )
    machine.finish(now)
