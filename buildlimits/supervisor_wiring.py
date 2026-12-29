"""Construct the cache watch and the recovery machine wired to it.

The two objects answer each other: recovery asks the watch for its live
holdings, while the watch asks recovery whether automatic recovery is already
pending. Neither can be built first in full, so this module owns the wiring and
the one late-resolved probe that keeps the cycle lazy.
"""

import dataclasses as dc
import typing as typ

from buildlimits import (
    cache_recovery,
    config_priority,
    drain_status,
    recovery_starvation,
)
from buildlimits.admission import Admission
from buildlimits.server_watch import ServerWatch

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits import cache_backends, config
    from buildlimits.cache_backend import CacheBackend, DetachedCacheBackend
    from buildlimits.groups import Groups
    from buildlimits.metrics import MetricsPort


@dc.dataclass(frozen=True, slots=True)
class Wiring:
    """Construction inputs shared by the cache watch and the recovery machine.

    Attributes
    ----------
    settings : config.SupervisorConfig
        The validated supervisor configuration.
    clock : Callable[[], float]
        Monotonic time, read per call by every late probe.
    admission : Admission
        Admission books; recovery reports its token counts here.
    metrics : MetricsPort
        Event metrics shared by the watch and recovery.
    server : DetachedCacheBackend | None
        The managed server the composition root built. The watch probes it and
        recovery drives its lifecycle, so both must see the same instance.
    backend : CacheBackend
        The backend the configured mode selected. The watch reads it for the
        composition answer, which every cache mode asks, including the
        in-scope ones whose work never leaves its group.
    """

    settings: config.SupervisorConfig
    clock: cabc.Callable[[], float]
    admission: Admission
    metrics: MetricsPort
    server: DetachedCacheBackend | None
    backend: CacheBackend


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
    ``watch_and_recovery(Wiring(settings, clock, admission, metrics,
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
    # Installed once the watch exists, because the permission it answers for
    # cannot be read before then. A bound method rather than a closure or a
    # forwarding method: the reference is resolved per call, so the watch's
    # later decisions are the ones that count, with no wrapper for DF12's
    # ``trivial-attribute-wrapper`` to reject.
    wiring.admission.cache_allowed = watch.cache_allowed
    recovery = cache_recovery.CacheRecovery(
        settings.cache_recovery,
        server,
        settings.recovery_marker,
        counts=wiring.admission.counts,
        # Read live: recovery asks on every step, not once per fault.
        fault_kind=lambda: watch.drain_fault_kind,
        zero_visible_roots=lambda: drain_status.zero_visible_roots(watch.drain),
        roots_are_visible=lambda: drain_status.roots_are_visible(watch.drain),
        metrics=wiring.metrics,
        hold_cache=watch.hold_cache,
        release_cache=watch.release_cache,
        drain_age=drain_age,
    )
    holder.append(recovery)
    return watch, recovery


def admission_for(
    settings: config.SupervisorConfig, backend: CacheBackend
) -> Admission:
    """Build the admission policy from the selected cache capabilities.

    Returns
    -------
    Admission
        The policy that accounts for the selected backend's work.

    Examples
    --------
    Direct mode keeps all work in scope, so admission need not hold a
    detached cache grant.
    """
    return Admission(
        cache_detached=not backend.in_scope_work,
        capacity=settings.slots,
        priority=config_priority.priority_for(settings),
    )


def bind_containment(groups: Groups, selected: cache_backends.Backends) -> None:
    """Bind only admitted scope paths and the slice directory for observation.

    This composition helper shares no registry with the selected adapter.
    """
    if selected.guard is not None:
        groups.guard = selected.guard(
            lambda ids: [groups.running[key].scope_dir for key in ids],
            lambda: groups.slice_dir,
        )
    groups.observer_kind = selected.observer_kind
