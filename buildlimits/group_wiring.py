"""Compose compiler placement, launch observation and verified drain cleanup.

The supervisor owns these bindings. Cache recovery wiring stays independent of
compiler-group lifetime and admission retains authority over token returns.
"""

import dataclasses as dc
import typing as typ

from buildlimits import (
    group_control,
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


@dc.dataclass(frozen=True, slots=True)
class Placement[Receipt: group_control.Held]:
    """Placement collaborators, e.g. a held receipt remains with its control."""

    control: group_control.Placement[Receipt]
    inputs: group_control.PlacementInputs
    start: cabc.Callable[[str], placement_observation.Span | None] | None


def launch_group[Receipt: group_control.Held](
    ports: supervisor_placement.LaunchPorts,
    placement: Placement[Receipt],
    effect: Launch,
) -> None:
    """Place through narrow ports, e.g. observation surrounds reply and release."""
    placement_observation.observe(
        lambda: supervisor_placement.launch(
            ports,
            effect,
            placement.control,
            placement.inputs,
        ),
        placement.start,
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
