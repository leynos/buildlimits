"""Compose compiler placement, launch observation and verified drain cleanup.

The supervisor owns these bindings. Cache recovery wiring stays independent of
compiler-group lifetime and admission retains authority over token returns.
"""

import dataclasses as dc
import functools as ft
import typing as typ

from buildlimits import (
    effect_dispatch,
    group_control,
    group_recovery,
    kache_guard,
    placement_observation,
    supervisor_placement,
    supervisor_shutdown,
)
from buildlimits.admission import GroupState
from buildlimits.effects import Launch
from buildlimits.groups import Groups
from buildlimits.journal import admitted_line

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import selectors

    from buildlimits.cache_backend import CacheBackend
    from buildlimits.config import SupervisorConfig
    from buildlimits.pending_request import Pending
    from buildlimits.supervisor import Supervisor
    from buildlimits.systemd import UserManager


@dc.dataclass(frozen=True, slots=True)
class CompilerInputs:
    """Construction ports, e.g. one backend shared with the cache watch."""

    settings: SupervisorConfig
    manager: UserManager
    clock: cabc.Callable[[], float]
    backend: CacheBackend


def compiler_groups(inputs: CompilerInputs, selector: selectors.BaseSelector) -> Groups:
    """Bind compiler resources to the supplied selector without launching work.

    Returns
    -------
    Groups
        Resource owner borrowing the supplied manager, clock and cache backend.

    Examples
    --------
    ``compiler_groups(inputs, selector)`` shares the event loop's selector.
    """
    return Groups(
        inputs.settings, inputs.manager, selector, inputs.clock, inputs.backend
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
        ft.partial(
            stop_mode,
            lambda: supervisor._stop_requested,
            lambda: supervisor._graceful_stop_requested or supervisor.admission.closing,
        ),
        ft.partial(supervisor_shutdown.fail_placement, supervisor),
        lambda group_id: supervisor._apply(
            supervisor.admission.launch_failed(group_id)
        ),
        ft.partial(effect_dispatch.record_admitted, supervisor),
        launched,
    )


def stop_mode(
    immediate: cabc.Callable[[], bool], graceful: cabc.Callable[[], bool]
) -> str:
    """Read fixed stop flags, e.g. two false callbacks select ``none``.

    Returns
    -------
    str
        The current placement stop mode.
    """
    if immediate():
        return "immediate"
    if graceful():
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
