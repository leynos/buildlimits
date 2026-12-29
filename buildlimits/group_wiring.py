"""Compose compiler placement, launch observation and verified drain cleanup.

The supervisor owns these bindings. Cache recovery wiring stays independent of
compiler-group lifetime and admission retains authority over token returns.
"""

import dataclasses as dc
import functools as ft
import typing as typ

from buildlimits import (
    group_control,
    kache_guard,
    placement_observation,
    supervisor_placement,
)
from buildlimits.admission_state import GroupState
from buildlimits.groups import Groups

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import selectors

    from buildlimits.admission_state import Group
    from buildlimits.cache_backend import CacheBackend
    from buildlimits.config import SupervisorConfig
    from buildlimits.effects import Launch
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
    ports: supervisor_placement.LaunchPorts,
    groups: Groups,
    start: cabc.Callable[[str], placement_observation.Span | None] | None,
    effect: Launch,
) -> None:
    """Place through explicit ports and record the supplied span factory."""
    placement_observation.observe(
        lambda: supervisor_placement.launch(
            ports, effect, groups, placement_inputs(groups)
        ),
        start,
        ports.stop_mode,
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


def draining_groups(groups: cabc.Mapping[str, Group]) -> set[str]:
    """Select groups requiring scope emptiness before admission can retire them.

    Returns
    -------
    set[str]
        Only draining groups, excluding running and server-drain records.
    """
    return {key for key, group in groups.items() if group.state is GroupState.DRAINING}
