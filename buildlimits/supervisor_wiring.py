"""Bind supervisor owners to explicit placement and recovery ports.

Cache watch and recovery answer each other through late-bound probes. Compiler
placement and scope cleanup receive only their selected callbacks and owners.
This composition module owns references to the supervisor aggregate, while the
workflows in supervisor_placement operate independently of that aggregate.
"""

import dataclasses as dc
import functools as ft
import typing as typ

from buildlimits import (
    cache_recovery,
    drain_status,
    effect_dispatch,
    group_recovery,
    group_wiring,
    recovery_starvation,
    supervisor_placement,
    supervisor_shutdown,
)
from buildlimits.effects import Launch
from buildlimits.journal import admitted_line
from buildlimits.server_watch import ServerWatch

if typ.TYPE_CHECKING:
    import collections.abc as cabc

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


def exec_outcome(supervisor: Supervisor, group_id: str) -> None:
    """Bind only the group owner and pending requests to execution recovery."""
    supervisor_placement.exec_outcome(
        supervisor.groups, supervisor.requests.pending, group_id
    )


def launch_group(
    supervisor: Supervisor, request_id: int, group_id: str, *, cached: bool
) -> None:
    """Compose explicit launch ports, e.g. stop is honoured before refusal."""
    requests = supervisor.requests
    admission = supervisor.admission
    apply_effects = supervisor._apply
    routine_lines = supervisor.routine_lines
    outcomes = supervisor.outcomes
    backend_name = supervisor.backend.name

    def launched(entry: Pending, group_id: str, *, cached: bool) -> None:
        """Write the routine line before recording a successful launch."""
        routine_lines.write(
            admitted_line(entry, cached=cached, cache_name=backend_name),
            routine=True,
        )
        outcomes.launched(entry, group_id)

    def launch_failed(group_id: str) -> None:
        """Apply failure effects, e.g. return a token after a refused placement."""
        apply_effects(admission.launch_failed(group_id))

    stop_mode = ft.partial(
        group_wiring.stop_mode,
        lambda: supervisor._stop_requested,
        lambda: supervisor._graceful_stop_requested or admission.closing,
    )
    failure = supervisor_shutdown.PlacementFailure(
        ft.partial(supervisor_shutdown.honour_stop_request, supervisor),
        lambda: admission.winding_down,
        launch_failed,
    )
    observation = effect_dispatch.AdmissionObservation(
        supervisor.settings.cache_mode, backend_name, supervisor.metrics
    )
    ports = supervisor_placement.LaunchPorts(
        lookup=requests.pending.__getitem__,
        notify=requests.notify,
        clock=supervisor.clock,
        stop_mode=stop_mode,
        fail_placement=ft.partial(supervisor_shutdown.fail_placement, failure),
        launch_failed=launch_failed,
        admitted=ft.partial(effect_dispatch.record_admitted, observation),
        launched=launched,
    )
    group_wiring.launch_group(
        ports,
        supervisor.groups,
        None if supervisor.tracer is None else supervisor.tracer.start,
        Launch(request_id, group_id, cached),
    )


def empty_groups(supervisor: Supervisor) -> None:
    """Bind cleanup callbacks at the supervisor composition boundary."""
    ports = group_recovery.EmptyPorts(
        supervisor.admission.groups.__getitem__,
        supervisor.admission.group_emptied,
        supervisor._apply,
        supervisor.outcomes.emptied,
        supervisor.groups.labels.take,
    )
    supervisor_placement.empty_groups(
        supervisor.groups,
        group_wiring.draining_groups(supervisor.admission.groups),
        ports,
    )
