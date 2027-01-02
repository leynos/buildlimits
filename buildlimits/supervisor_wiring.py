"""Construct the cache watch and the recovery machine wired to it.

The two objects answer each other: recovery asks the watch for its live
holdings, while the watch asks recovery whether automatic recovery is already
pending. Neither can be built first in full, so this module owns the wiring and
the one late-resolved probe that keeps the cycle lazy.
"""

import dataclasses as dc
import typing as typ

from buildlimits import cache_recovery, drain_status, recovery_starvation
from buildlimits.server_watch import ServerWatch

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits import cache_backends, config
    from buildlimits.admission import Admission
    from buildlimits.cache_backend import CacheBackend, DetachedCacheBackend
    from buildlimits.metrics import MetricsPort
    from buildlimits.supervisor import Supervisor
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


def wiring_for(supervisor: Supervisor, built: cache_backends.Backends) -> Wiring:
    """Share the selected backend pair between the watch and recovery.

    Parameters
    ----------
    supervisor : Supervisor
        Owner of the settings, user manager, clock, books and metrics port.
    built : Backends
        Both adapters from one backend selection.

    Returns
    -------
    Wiring
        Inputs under which recovery always drives the very server the watch
        probes.
    """
    return Wiring(
        supervisor.settings,
        supervisor.manager,
        supervisor.clock,
        supervisor.admission,
        supervisor.metrics,
        built.managed,
        built.composition,
    )


def watch_and_recovery(
    wiring: Wiring,
) -> tuple[ServerWatch, cache_recovery.CacheRecovery]:
    """Build the cache watch, then the recovery machine wired to it.

    The watch is built first because recovery reads its live holdings, so the
    pending probe reached through ``holder`` is resolved late, per call, and
    sees the finished recovery machine.

    Returns
    -------
    tuple[ServerWatch, cache_recovery.CacheRecovery]
        The cache watch, then the recovery machine.

    Examples
    --------
    ``watch_and_recovery(Wiring(settings, manager, clock, admission, metrics,
    server, backend))`` returns a watch whose ``automatic_recovery_pending``
    reads the recovery machine built in the same call.
    """
    settings = wiring.settings
    server = wiring.server
    holder: list[cache_recovery.CacheRecovery] = []

    drain_age = recovery_starvation.RetainedDrainAge()

    def automatic_recovery_pending() -> bool:
        """Report whether recovery has work it would start without demand.

        Returns
        -------
        bool
            Whether the recovery machine reports a pending automatic step.
        """
        return bool(holder[0].describe(wiring.clock())["pending"])

    watch = ServerWatch(
        server,
        wiring.admission,
        settings.cache_mode,
        wiring.backend,
        clock=wiring.clock,
        metrics=wiring.metrics,
        automatic_recovery_pending=automatic_recovery_pending,
        drain_age=drain_age,
    )
    recovery = cache_recovery.CacheRecovery(
        settings.cache_recovery,
        server,
        settings.recovery_marker,
        counts=wiring.admission.counts,
        # Read live: recovery asks on every step, not once per fault.
        fault_kind=lambda: watch.drain_fault_kind,
        zero_visible_roots=lambda: drain_status.zero_visible_roots(watch.drain),
        roots_are_visible=lambda: drain_status.roots_are_visible(watch.drain),
        cache_mode=settings.cache_mode,
        metrics=wiring.metrics,
        hold_cache=watch.hold_cache,
        release_cache=watch.release_cache,
        drain_age=drain_age,
    )
    holder.append(recovery)
    return watch, recovery
