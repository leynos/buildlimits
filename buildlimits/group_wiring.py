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


def placement_inputs(
    wall_clock: group_control.WallClock,
    cache_notice: group_control.CacheNotice,
    refresh_guard: cabc.Callable[[], None],
) -> group_control.PlacementInputs:
    """Bind observations, e.g. a direct build supplies an inert guard callback.

    Returns
    -------
    PlacementInputs
        Explicit clock, reply metadata and guard callback for one placement.
    """
    return group_control.PlacementInputs(wall_clock, refresh_guard, cache_notice)


def launch_group(
    ports: supervisor_placement.LaunchPorts,
    groups: Groups,
    start: cabc.Callable[[str], placement_observation.Span | None] | None,
    effect: Launch,
) -> None:
    """Place through explicit ports and record the supplied span factory."""
    placement_observation.observe(
        lambda: supervisor_placement.launch(
            ports,
            effect,
            groups,
            placement_inputs(
                groups.wall_clock,
                groups.cache_notice,
                ft.partial(
                    kache_guard.refresh,
                    enabled=kache_guard.guarded(groups),
                    guard=groups.guard,
                    slice_dir=groups.slice_dir,
                    admitted=kache_guard.admitted_scopes(groups),
                ),
            ),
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
