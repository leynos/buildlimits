"""Construct independent readers of the same drain and transaction state."""

import dataclasses as dc
import typing as typ

from buildlimits import drain_status, recovery_starvation, server_drain
from buildlimits.cache_recovery import CacheRecovery
from buildlimits.recovery_outlook import Transaction, project
from buildlimits.server_watch import ServerWatch

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits import config
    from buildlimits.admission import Admission
    from buildlimits.cache_backend import CacheBackend, DetachedCacheBackend
    from buildlimits.metrics import MetricsPort
    from buildlimits.systemd import UserManager


@dc.dataclass(frozen=True, slots=True)
class Wiring:
    """Construction inputs shared by the cache watch and the recovery machine.

    Attributes
    ----------
    settings : config.SupervisorConfig
        The validated supervisor configuration.
    manager : UserManager
        The user manager port used to drive the cache unit.
    clock : Callable[[], float]
        Monotonic time, read per call by every late probe.
    admission : Admission
        Admission books; recovery reports its token counts here.
    metrics : MetricsPort
        Event metrics shared by the watch and recovery.
    server : DetachedCacheBackend
        The managed server the composition root built. The watch probes it and
        recovery drives its lifecycle, so both must see the same instance.
    backend : CacheBackend
        The backend the configured mode selected. The watch reads it for the
        composition answer, which every cache mode asks, including the
        in-scope ones whose work never leaves its group.
    """

    settings: config.SupervisorConfig
    manager: UserManager
    clock: cabc.Callable[[], float]
    admission: Admission
    metrics: MetricsPort
    server: DetachedCacheBackend
    backend: CacheBackend


def watch_and_recovery(
    wiring: Wiring,
) -> tuple[ServerWatch, CacheRecovery]:
    """Build the cache watch, then the recovery machine wired to it.

    The pending probe reads the same transaction cell and drain observations
    as the driver. It needs neither a reference to the driver nor status output.

    Returns
    -------
    tuple[ServerWatch, CacheRecovery]
        The cache watch, then the recovery machine.

    Examples
    --------
    ``watch_and_recovery(Wiring(settings, manager, clock, admission, metrics,
    server, backend))`` returns a watch whose ``automatic_recovery_pending``
    reads the recovery machine built in the same call.
    """
    settings = wiring.settings
    server = wiring.server
    transaction = Transaction(settings.cache_recovery)
    drain = server_drain.DrainState()

    drain_age = recovery_starvation.RetainedDrainAge()

    def automatic_recovery_pending() -> bool:
        """Report whether recovery has work it would start without demand.

        Returns
        -------
        bool
            Whether the recovery machine reports a pending automatic step.
        """
        now = wiring.clock()
        reading = recovery_starvation.StarvationReading(
            cache_mode=settings.cache_mode,
            policy=transaction.policy,
            cooling=transaction.state.cooling,
            now=now,
            counts=wiring.admission.counts(),
            fault_kind=drain.kind,
            zero_visible_roots=drain_status.zero_visible_roots(drain),
            drain_age=drain_age.elapsed(now),
        )
        return project(transaction, reading).pending

    watch = ServerWatch(
        server,
        wiring.admission,
        settings.cache_mode,
        wiring.backend,
        drain=drain,
        clock=wiring.clock,
        metrics=wiring.metrics,
        automatic_recovery_pending=automatic_recovery_pending,
        drain_age=drain_age,
    )
    # Installed once the watch exists, because the permission it answers for
    # cannot be read before then. A bound method rather than a closure or a
    # forwarding method: the reference is resolved per call, so the watch's
    # later decisions are the ones that count, with no wrapper for DF12's
    # ``trivial-attribute-wrapper`` to reject.
    wiring.admission.cache_allowed = watch.cache_allowed
    recovery = CacheRecovery(
        transaction,
        server,
        settings.recovery_marker,
        counts=wiring.admission.counts,
        # Read live: recovery asks on every step, not once per fault.
        fault_kind=lambda: drain.kind,
        zero_visible_roots=lambda: drain_status.zero_visible_roots(drain),
        roots_are_visible=lambda: drain_status.roots_are_visible(drain),
        cache_mode=settings.cache_mode,
        metrics=wiring.metrics,
        hold_cache=watch.hold_cache,
        release_cache=watch.release_cache,
        drain_age=drain_age,
    )
    return watch, recovery
