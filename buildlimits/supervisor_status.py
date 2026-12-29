"""Bind supervisor-owned observations to the narrow status source port.

Only this composition adapter reaches through the live supervisor. Status
collection calls the bound reader once with its supplied monotonic instant.
For example repeated rendering never reads the supervisor again.
"""

import typing as typ

from buildlimits import drain_status, kache_guard, recovery_outlook
from buildlimits.status_sampling import Inputs, Source
from buildlimits.status_snapshot import Cache, Compiler, Lifecycle, Pool, Waiting

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.pending_request import Pending
    from buildlimits.supervisor import Supervisor


def bind(supervisor: Supervisor) -> Source:
    """Bind the owner, e.g. collect(bind(supervisor), 10.0) reads one turn.

    Returns
    -------
    Source
        A reader restricted to capturing status inputs at the supplied instant.
    """
    return Source(lambda now: capture(supervisor, now))


def capture(supervisor: Supervisor, now: float) -> Inputs:
    """Collect one status observation, e.g. capture(supervisor, 10.0) reads one turn.

    All elapsed times use the supplied monotonic instant. Host probes can
    finish later and do not provide an atomic view of the machine.

    Returns
    -------
    Inputs
        Captured observations and the descriptor budget needed for sampling.
    """
    admission = supervisor.admission
    counts = admission.counts()
    server = supervisor.server
    recovery = recovery_outlook.RecoverySnapshot(
        now,
        supervisor.recovery.view.transaction.state,
        supervisor.recovery.view.outlook(now, counts=counts),
        diagnostic_text=supervisor.recovery.view.transaction.diagnostic_text,
    )
    drain_action = drain_status.recovery_action(
        server.drain, is_pending=lambda: recovery.outlook.pending
    )
    return Inputs(
        pool=Pool(counts=counts, device=str(supervisor.settings.device)),
        cache=Cache(
            mode=supervisor.settings.cache_mode,
            enabled=admission.cached,
            strays=tuple(_stray_kache_processes(supervisor)),
            stray_source=(
                (
                    "last_guard_poll"
                    if supervisor.groups.guard.observed
                    else "unavailable"
                )
                if kache_guard.guarded(supervisor.groups)
                else None
            ),
            fault=server.drain_fault,
            kind=server.drain_fault_kind,
            attempts=server.drain_attempts,
            action=drain_action or supervisor.loop.recovery_action,
            fallback=drain_status.recovery_action_is_fallback(
                server.drain, is_pending=lambda: recovery.outlook.pending
            ),
        ),
        recovery=recovery,
        lifecycle=Lifecycle(
            healthy=admission.healthy,
            closing=admission.closing,
            restarting=admission.winding_down,
            stop_stage=_stop_stage(supervisor, now),
            health_reason=supervisor.health_reason,
        ),
        queued=_waiting(supervisor.requests.pending, admission.queue),
        groups=tuple(_compilers(supervisor)),
        descriptor_budget=supervisor.requests.descriptors,
        retained=supervisor.requests.retained,
        outcomes=supervisor.outcomes.describe(),
        retention=supervisor.outcomes.retention(),
    )


def _stop_stage(supervisor: Supervisor, now: float) -> str:
    """Name the stop's stage, or ``none`` outside a stop.

    Returns
    -------
    str
        One of ``none``, ``draining``, ``slow`` or ``blocked``.
    """
    stage = supervisor.stop_watch.stage(now)
    return "none" if stage is None else stage.value


def _compilers(supervisor: Supervisor) -> cabc.Iterator[Compiler]:
    """Capture group metadata before a completed request leaves the ledger.

    Yields
    ------
    Compiler
        Group observations in ledger order.
    """
    for group in supervisor.admission.groups.values():
        entry = supervisor.requests.pending.get(group.request_id)
        metadata = supervisor.requests.completed_metadata.get(group.group_id, {})
        admitted = entry.admitted if entry else metadata.get("admitted")
        if not isinstance(admitted, (float, int)):
            admitted = None
        label = entry.request.label if entry else metadata.get("label")
        directory = entry.request.cwd if entry else metadata.get("directory")
        yield Compiler(
            group=group.group_id,
            state=group.state.value,
            cached=group.cached,
            metadata_available=entry is not None or bool(metadata),
            label=label if isinstance(label, str) else None,
            directory=directory if isinstance(directory, str) else None,
            admitted=admitted,
        )


def _stray_kache_processes(supervisor: Supervisor) -> list[int]:
    """Read the current stray cache processes, when this mode can have any.

    Only an in-scope cache runs inside an admitted group, so only it can leave
    a process behind there; every other mode reports an empty list without
    touching ``/proc`` or the slice. Reusing the last guard poll keeps
    diagnostic queries from scanning the slice.
    That sample can be incomplete or stale and is explicitly labelled as such.

    Returns
    -------
    list[int]
        The uncovered kache process identifiers, empty when the mode is not
        guarded or the guard found none.
    """
    groups = supervisor.groups
    if not kache_guard.guarded(groups):
        return []
    return list(groups.guard.pids[:512])


def _waiting(
    pending: cabc.Mapping[int, Pending], queue: cabc.Iterable[int]
) -> tuple[Waiting, ...]:
    """Preserve ledger order and omit missing requester metadata.

    Returns
    -------
    tuple[Waiting, ...]
        Recorded requests in queue order.
    """
    return tuple(
        Waiting(
            request_id,
            pending[request_id].request.label,
            pending[request_id].request.cwd,
            pending[request_id].arrived,
            pending[request_id].priority_class,
        )
        for request_id in queue
        if request_id in pending
    )
