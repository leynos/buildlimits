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

from buildlimits.journal import log
from buildlimits.recovery_reclaim import restart_fault
from buildlimits.systemd import SystemdError

if typ.TYPE_CHECKING:
    from buildlimits.cache_recovery import CacheRecovery


def retire(machine: CacheRecovery, now: float) -> None:
    """End the transaction without a stop and restore composition.

    Parameters
    ----------
    machine : CacheRecovery
        The transaction whose premise lapsed.
    now : float
        Current monotonic time.
    """
    try:
        machine.barrier.clear()
        machine.cache.start()
    except (OSError, SystemdError) as error:
        machine.fail(now, restart_fault(error, machine.barrier))
        return
    machine.release_cache()
    # Retire the age here: a new drain may land before the next idle tick.
    machine.drain_age.observe(0, now=now)
    machine.record_fault(None)
    with contextlib.suppress(OSError):
        log(
            "cache recovery: attribution returned every retained token; "
            "the cache was not stopped"
        )
    machine.finish(now)
