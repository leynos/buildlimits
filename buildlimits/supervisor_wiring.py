"""Construct the cache watch and the recovery machine wired to it.

The two objects answer each other: recovery asks the watch for its live
holdings, while the watch asks recovery whether automatic recovery is already
pending. Neither can be built first in full, so this module owns the wiring and
the one late-resolved probe that keeps the cycle lazy.
"""

import dataclasses as dc
import functools as ft
import typing as typ

from buildlimits import (
    cache_recovery,
    drain_status,
    effect_dispatch,
    group_control,
    group_recovery,
    kache_guard,
    placement_observation,
    recovery_starvation,
    supervisor_placement,
    supervisor_shutdown,
)
from buildlimits.admission import GroupState
from buildlimits.effects import Launch
from buildlimits.groups import Groups
from buildlimits.journal import admitted_line
from buildlimits.server_watch import ServerWatch

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import selectors

    from buildlimits import config
    from buildlimits.admission import Admission
    from buildlimits.cache_backend import CacheBackend, DetachedCacheBackend
    from buildlimits.metrics import MetricsPort
    from buildlimits.pending_request import Pending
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
        cache_mode=settings.cache_mode,
        metrics=wiring.metrics,
        hold_cache=watch.hold_cache,
        release_cache=watch.release_cache,
        drain_age=drain_age,
    )
    holder.append(recovery)
    return watch, recovery


def compiler_groups(wiring: Wiring, selector: selectors.BaseSelector) -> Groups:
    """Bind Linux placement and drain to the supervisor's single selector.

    Returns
    -------
    Groups
        Resource owner sharing the watch's manager, clock and cache backend.
    """
    return Groups(
        wiring.settings, wiring.manager, selector, wiring.clock, wiring.backend
    )


def placement_inputs(groups: Groups) -> group_control.PlacementInputs:
    """Bind only observations the placement workflow requires from its owner.

    This is the composition edge for guard, clock and reply metadata. It adds
    no resource lifetime or admission state to the workflow.

    Returns
    -------
    PlacementInputs
        The callbacks borrowed from the resource owner for this launch.
    """
    return group_control.PlacementInputs(
        groups.wall_clock,
        ft.partial(kache_guard.refresh_guard, groups),
        groups.cache_notice,
    )


def launch_group(
    supervisor: Supervisor, request_id: int, group_id: str, *, cached: bool
) -> None:
    """Compose the resource owner's observations with the placement workflow."""
    ports = launch_ports(supervisor)
    placement_observation.observe(
        lambda: supervisor_placement.launch(
            ports,
            Launch(request_id, group_id, cached),
            supervisor.groups,
            placement_inputs(supervisor.groups),
        ),
        None if supervisor.tracer is None else supervisor.tracer.start,
        ports.stop_mode,
    )


def launch_ports(supervisor: Supervisor) -> supervisor_placement.LaunchPorts:
    """Bind the owner once, e.g. admission failure applies its returned effects.

    Returns
    -------
    LaunchPorts
        Request, admission and observation callbacks for the placement workflow.
    """

    def launched(entry: Pending, group_id: str, *, cached: bool) -> None:
        """Write the routine line before recording a successful launch."""
        supervisor.routine_lines.write(
            admitted_line(entry, cached=cached, cache_name=supervisor.backend.name),
            routine=True,
        )
        supervisor.outcomes.launched(entry, group_id)

    return supervisor_placement.LaunchPorts(
        supervisor.requests.pending.__getitem__,
        supervisor.requests.notify,
        supervisor.clock,
        ft.partial(stop_mode, supervisor),
        ft.partial(supervisor_shutdown.fail_placement, supervisor),
        lambda group_id: supervisor._apply(
            supervisor.admission.launch_failed(group_id)
        ),
        ft.partial(effect_dispatch.record_admitted, supervisor),
        launched,
    )


def stop_mode(supervisor: Supervisor) -> str:
    """Read fixed stop flags at composition, e.g. immediate dominates graceful.

    Returns
    -------
    str
        The current placement stop mode.
    """
    if supervisor._stop_requested:
        return "immediate"
    if supervisor._graceful_stop_requested or supervisor.admission.closing:
        return "graceful"
    return "none"


def empty_groups(supervisor: Supervisor) -> None:
    """Bind admission and outcome ports for verified scope cleanup."""
    ports = group_recovery.EmptyPorts(
        supervisor.admission.groups.__getitem__,
        supervisor.admission.group_emptied,
        supervisor._apply,
        supervisor.outcomes.emptied,
        supervisor.groups.labels.take,
    )
    draining = {
        key
        for key, group in supervisor.admission.groups.items()
        if group.state is GroupState.DRAINING
    }
    group_recovery.empty_groups(draining, supervisor.groups, ports)
