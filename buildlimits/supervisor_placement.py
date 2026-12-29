"""Place admitted groups through explicit request, admission and observation ports.

group_wiring binds these callbacks. Tracing is recorded separately around
this workflow, while the placement receipt remains owned until release.
"""

import dataclasses as dc
import functools as ft
import typing as typ

from buildlimits import (
    effect_dispatch,
    group_control,
    group_recovery,
    group_wiring,
    supervisor_shutdown,
)
from buildlimits.effects import Launch
from buildlimits.journal import admitted_line
from buildlimits.protocol import Admitted

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.pending_request import Pending
    from buildlimits.supervisor import Supervisor


class AdmissionRecorder(typ.Protocol):
    """Observe admission before notification, e.g. emit queue wait metrics."""

    def __call__(self, entry: Pending, /, *, cached: bool) -> None:
        """Record the selected cache path without releasing the held child."""
        ...


class LaunchRecorder(typ.Protocol):
    """Observe release, e.g. record the routine line and launch outcome."""

    def __call__(self, entry: Pending, group_id: str, /, *, cached: bool) -> None:
        """Record a released child without controlling admission."""
        ...


@dc.dataclass(frozen=True, slots=True)
class LaunchPorts:
    """Dependencies for one admission, e.g. lookup resolves its pending request."""

    lookup: cabc.Callable[[int], Pending]
    notify: cabc.Callable[[int, Admitted], None]
    clock: cabc.Callable[[], float]
    stop_mode: cabc.Callable[[], str]
    fail_placement: cabc.Callable[[Pending, str], None]
    launch_failed: cabc.Callable[[str], None]
    admitted: AdmissionRecorder
    launched: LaunchRecorder


def launch[Receipt: group_control.Held](
    ports: LaunchPorts,
    effect: Launch,
    control: group_control.Placement[Receipt],
    inputs: group_control.PlacementInputs,
) -> tuple[str, str, str]:
    """Place and reply before release, e.g. a lost requester abandons its receipt.

    Returns
    -------
    tuple[str, str, str]
        The outcome, diagnostic category and observed stop mode.
    """
    request_id, group_id, cached = effect.request_id, effect.group_id, effect.cached
    entry = ports.lookup(request_id)
    mark_admission(ports.clock, entry, inputs.wall_clock)
    inputs.refresh_guard()
    running = control.place(entry, group_id, cached=cached)
    if running is None:
        mode = ports.stop_mode()
        ports.fail_placement(entry, group_id)
        mode = max(
            (mode, ports.stop_mode()), key=("none", "graceful", "immediate").index
        )
        outcome = "restarting" if mode == "graceful" else "launch_failed"
        return outcome, "scope_placement", mode
    notice = inputs.cache_notice(entry, cached=cached)
    ports.admitted(entry, cached=cached)
    ports.notify(request_id, Admitted(group_id, cached, notice))
    if entry.conn is None:
        control.abandon_held(running)
        outcome, category = "requester_gone", "requester_unavailable"
    elif control.release(running) is False:
        outcome, category = "release_failed", "launch_release"
    else:
        ports.launched(entry, group_id, cached=cached)
        return "admitted", "none", ports.stop_mode()
    entry.exec_error = running.exec_error
    ports.launch_failed(group_id)
    return outcome, category, ports.stop_mode()


def mark_admission(
    clock: cabc.Callable[[], float], entry: Pending, wall_clock: group_control.WallClock
) -> None:
    """Capture paired decision clocks before placement, e.g. before guard reads."""
    entry.admitted = clock()
    entry.admitted_at = wall_clock()


def exec_outcome(supervisor: Supervisor, group_id: str) -> None:
    """Record why a released child could not execute its compiler."""
    outcome = supervisor.groups.exec_outcome(group_id)
    if outcome is None:
        return
    request_id, message = outcome
    entry = supervisor.requests.pending.get(request_id)
    if entry is not None:
        entry.exec_error = message


def launch_group(
    supervisor: Supervisor, request_id: int, group_id: str, *, cached: bool
) -> None:
    """Compose the resource owner's observations with the placement workflow."""
    ports = launch_ports(supervisor)
    group_wiring.launch_group(
        ports,
        supervisor.groups,
        None if supervisor.tracer is None else supervisor.tracer.start,
        Launch(request_id, group_id, cached),
    )


def launch_ports(supervisor: Supervisor) -> LaunchPorts:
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

    return LaunchPorts(
        supervisor.requests.pending.__getitem__,
        supervisor.requests.notify,
        supervisor.clock,
        ft.partial(
            group_wiring.stop_mode,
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


def empty_groups(supervisor: Supervisor) -> None:
    """Bind admission and outcome ports for verified scope cleanup."""
    ports = group_recovery.EmptyPorts(
        supervisor.admission.groups.__getitem__,
        supervisor.admission.group_emptied,
        supervisor._apply,
        supervisor.outcomes.emptied,
        supervisor.groups.labels.take,
    )
    draining = group_wiring.draining_groups(supervisor.admission.groups)
    group_recovery.empty_groups(draining, supervisor.groups, ports)
