"""The status document that the supervisor reports about itself.

Guildmaster reports no free, held or waiting counts, and probing its pool by
reading it would take a token. The status therefore comes from the
supervisor's own state: capacity, held tokens, waiting requests, running and
draining groups, and whether new groups are being cached. :func:`describe`
samples typed observations inside the supervisor through :func:`sample`,
then calls :func:`buildlimits.status_snapshot.project`. The resulting
:class:`~buildlimits.status_snapshot.Snapshot` contains
:class:`~buildlimits.admission_state.Counts`,
:class:`~buildlimits.recovery_outlook.RecoverySnapshot` and the queue,
compiler, cache and lifecycle values defined in
:mod:`buildlimits.status_snapshot`. Projection allocates fresh mutable
containers without changing those observations. :mod:`buildlimits.status_client`
fetches it, :mod:`buildlimits.status_render` presents it, and
:mod:`buildlimits.status_cli` is the operator command.
"""

import resource
import typing as typ

from buildlimits import descriptors, drain_status, kache_guard, recovery_outlook
from buildlimits.status_snapshot import (
    Cache,
    Compiler,
    Diagnostics,
    Lifecycle,
    Pool,
    Snapshot,
    Waiting,
    project,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.pending_request import Pending
    from buildlimits.supervisor import Supervisor


def describe(supervisor: Supervisor) -> dict[str, object]:
    """Describe a supervisor's current state.

    Parameters
    ----------
    supervisor : Supervisor
        The running supervisor.

    Returns
    -------
    dict[str, object]
        A JSON-compatible document with queue budgets and live descriptor gauges.
        Failed enumeration reports an unknown count and its errno; unlimited
        limits use ``-1``. Compatibility limit aliases share the same sample.
        The ``admission`` object separates readiness from ``healthy``: it reports
        ``state``, ``ready``, a count-only ``reason``, and the ``running``,
        ``draining``, ``server_drain`` and ``queued`` counts. Its six states are
        ``ready``, ``saturated``, ``draining``, ``blocked``, ``closing`` and
        ``unhealthy``; only the first three set ``ready`` to true. The queued
        count comes from the admission queue, and cache reachability does not
        affect this classification. The function only reads this ledger; it
        does not release tokens. When outcome recording is on, a top-level
        ``retention`` section reports the effective limits and the active
        file's retained row count, bytes and observation span. Closed-history
        counts belong to the archive command's report, which owns that state.
    """
    return project(sample(supervisor, supervisor.clock()))


def sample(supervisor: Supervisor, now: float) -> Snapshot:
    """Collect one status observation, e.g. sample(supervisor, clock()).

    All elapsed times use the supplied monotonic instant. Host probes can
    finish later and do not provide an atomic view of the machine.

    Returns
    -------
    Snapshot
        Status data without live resource handles.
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
    return Snapshot(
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
        diagnostics=Diagnostics(
            descriptors=_descriptor_metrics(supervisor),
            outcomes=supervisor.outcomes.describe(),
            retention=supervisor.outcomes.retention(),
        ),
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


def _descriptor_metrics(supervisor: Supervisor) -> dict[str, int | None]:
    """Sample process headroom without making failed enumeration fatal.

    Returns
    -------
    dict[str, int | None]
        Fixed gauges; failed enumeration leaves usage unknown with its errno.
    """
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    try:
        count = len(descriptors.open_descriptors_except(()))
    except OSError as error:
        count, sampling_errno = None, error.errno
    else:
        sampling_errno = None
    return supervisor.requests.descriptors.describe(
        supervisor.requests.retained,
        sample={
            "soft": soft,
            "hard": hard,
            "open": count,
            "soft_limit": soft,
            "hard_limit": hard,
            "sampling_errno": sampling_errno,
        },
    )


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
