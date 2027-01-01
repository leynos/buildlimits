"""The status document that the supervisor reports about itself.

Guildmaster reports no free, held or waiting counts, and probing its pool by
reading it would take a token. The status therefore comes from the
supervisor's own state: capacity, held tokens, waiting requests, running and
draining groups, and whether new groups are being cached. :func:`describe`
builds that document inside the supervisor. :mod:`buildlimits.status_client`
fetches it, :mod:`buildlimits.status_render` presents it, and
:mod:`buildlimits.status_cli` is the operator command.
"""

import resource
import typing as typ

from buildlimits import admission_readiness, descriptors, drain_status, kache_guard
from buildlimits.priority_policy import PriorityClass

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission_state import Counts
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
    admission = supervisor.admission
    now = supervisor.clock()
    counts = admission.counts()
    recovery = supervisor.recovery.describe(now)
    strays = _stray_kache_processes(supervisor)
    drain_action = drain_status.recovery_action(
        supervisor.server.drain,
        is_pending=supervisor.server.automatic_recovery_pending,
    )
    queued = queued_requests(supervisor.requests.pending, admission.queue, now)
    document: dict[str, object] = {
        "capacity": supervisor.settings.slots,
        "held": admission.tokens_held(),
        "healthy": admission.healthy,
        "restarting": admission.winding_down,
        # How far a stop has outlasted the drain timeout; ``none`` outside a
        # stop, so a reader can tell "not stopping" from "not reporting".
        "stop_stage": _stop_stage(supervisor, now),
        "health_reason": supervisor.health_reason,
        "drain_fault": supervisor.server.drain_fault,
        "drain_fault_kind": supervisor.server.drain_fault_kind,
        "drain_attempts": supervisor.server.drain_attempts,
        "recovery_action": drain_action or supervisor.loop.recovery_action,
        # True only for the cache-recovery text that tells the operator the
        # command is a fallback; the loop's own action never is.
        "recovery_action_is_fallback": bool(
            drain_action
            and drain_status.recovery_action_is_fallback(
                supervisor.server.drain,
                is_pending=supervisor.server.automatic_recovery_pending,
            )
        ),
        **_pool_configuration(supervisor),
        # A fault, not a token holder: a stray cache process outside every
        # admitted scope is reported and nothing else. Always present, so a
        # reader can distinguish "no strays" from "not guarded".
        "stray_kache_processes": strays,
        # Recovery never takes a waiting request's place, so the queue is
        # reported exactly as admission holds it.
        "cache_recovery": recovery,
        "admission": _admission_document(supervisor, counts, recovery, queued),
        "queued": queued,
        "groups": _group_documents(supervisor, now),
        "descriptors": _descriptor_metrics(supervisor),
    }
    outcome_status = supervisor.outcomes.describe()
    if outcome_status is not None:
        document["cache_outcomes"] = outcome_status
    retention_status = supervisor.outcomes.retention()
    if retention_status is not None:
        document["retention"] = retention_status
    return document


def _pool_configuration(supervisor: Supervisor) -> dict[str, object]:
    """Describe the pool and cache settings reported by status.

    Parameters
    ----------
    supervisor : Supervisor
        The supervisor whose configured pool is being reported.

    Returns
    -------
    dict[str, object]
        The pool backend, scope, capacity source, device and cache state.

    Examples
    --------
    >>> from types import SimpleNamespace as Namespace
    >>> settings = Namespace(pool_backend="local", device=None, cache_mode="direct")
    >>> supervisor = Namespace(settings=settings, admission=Namespace(cached=False))
    >>> _pool_configuration(supervisor)["capacity_source"]
    'enforced'
    """
    backend = supervisor.settings.pool_backend
    return {
        "device": str(supervisor.settings.device) if backend == "guildmaster" else None,
        "pool_backend": backend,
        "pool_scope": "supervisor" if backend == "local" else "shared",
        "capacity_source": "enforced" if backend == "local" else "configured",
        "cache_mode": supervisor.settings.cache_mode,
        "caching": supervisor.admission.cached,
    }


def _stop_stage(supervisor: Supervisor, now: float) -> str:
    """Name the stop's stage, or ``none`` outside a stop.

    Returns
    -------
    str
        One of ``none``, ``draining``, ``slow`` or ``blocked``.
    """
    stage = supervisor.stop_watch.stage(now)
    return "none" if stage is None else stage.value


def _admission_document(
    supervisor: Supervisor,
    counts: Counts,
    recovery: dict[str, object],
    queued: list[dict[str, object]],
) -> dict[str, object]:
    """Build readiness fields from the already sampled admission ledger.

    Parameters
    ----------
    supervisor : Supervisor
        The current supervisor, read for health and immediate drain facts.
    counts : Counts
        The authoritative group and queue counts sampled for this snapshot.
    recovery : dict[str, object]
        The recovery outlook sampled once by :func:`describe`.
    queued : list[dict[str, object]]
        The waiting requests shown in this same document.

    Returns
    -------
    dict[str, object]
        The admission state, readiness, reason and operational counts.

    Examples
    --------
    >>> from types import SimpleNamespace as Namespace
    >>> supervisor = Namespace(
    ...     admission=Namespace(healthy=True, closing=False, queue=[]),
    ...     server=Namespace(drain_fault_kind=None),
    ...     requests=Namespace(pending={}),
    ... )
    >>> counts = admission_readiness.Counts(
    ...     capacity=1, held=0, running=0, draining=0, server_drain=0,
    ...     queued=0, cached_moving=0,
    ... )
    >>> recovery = {
    ...     "automatic": False, "phase": "idle", "attempts": 0,
    ...     "pending": False,
    ... }
    >>> _admission_document(supervisor, counts, recovery, [])["ready"]
    True
    """
    recovery_pending = typ.cast("bool", recovery["pending"])
    readiness = admission_readiness.classify(
        admission_readiness.ReadinessFacts(
            healthy=supervisor.admission.healthy,
            closing=supervisor.admission.closing,
            counts=counts,
            drain_fault_kind=supervisor.server.drain_fault_kind,
            recovery_automatic=typ.cast("bool", recovery["automatic"]),
            recovery_phase=typ.cast("str", recovery["phase"]),
            recovery_attempts=typ.cast("int", recovery["attempts"]),
            recovery_pending=recovery_pending,
        )
    )
    return {
        "state": readiness.state,
        "ready": readiness.ready,
        "reason": readiness.reason,
        "running": counts.running,
        "draining": counts.draining,
        "server_drain": counts.server_drain,
        "queued": counts.queued,
        **_queued_by_class(queued),
    }


def _queued_by_class(queued: list[dict[str, object]]) -> dict[str, int]:
    """Split the recorded waiting requests by priority class.

    Returns
    -------
    dict[str, int]
        The gating and ordinary counts, both present so a reader never has to
        tell "none" from "not reported".
    """
    gating = sum(
        1 for entry in queued if entry["priority"] == PriorityClass.GATING.value
    )
    return {"queued_gating": gating, "queued_ordinary": len(queued) - gating}


def _group_documents(supervisor: Supervisor, now: float) -> list[dict[str, object]]:
    """Build the detailed group view without mutating request accounting.

    Parameters
    ----------
    supervisor : Supervisor
        The current supervisor and its read-only group metadata.
    now : float
        The monotonic timestamp sampled for the snapshot.

    Returns
    -------
    list[dict[str, object]]
        Group details in the ledger's existing iteration order.

    Examples
    --------
    >>> from types import SimpleNamespace as Namespace
    >>> from buildlimits.admission import Group
    >>> supervisor = Namespace(
    ...     admission=Namespace(groups={"g1": Group("g1", 1, b"+", cached=False)}),
    ...     requests=Namespace(pending={}, completed_metadata={}),
    ... )
    >>> _group_documents(supervisor, 1.0)[0]["running_seconds"] is None
    True
    """
    groups: list[dict[str, object]] = []
    for group in supervisor.admission.groups.values():
        entry = supervisor.requests.pending.get(group.request_id)
        metadata = supervisor.requests.completed_metadata.get(group.group_id, {})
        admitted = entry.admitted if entry else metadata.get("admitted")
        if not isinstance(admitted, (float, int)):
            admitted = None
        groups.append({
            "group": group.group_id,
            "state": group.state.value,
            "cached": group.cached,
            "metadata_available": entry is not None or bool(metadata),
            "label": entry.request.label if entry else metadata.get("label"),
            "directory": entry.request.cwd if entry else metadata.get("directory"),
            "running_seconds": None if admitted is None else round(now - admitted, 1),
        })
    return groups


def _stray_kache_processes(supervisor: Supervisor) -> list[int]:
    """Read the current stray cache processes, when this mode can have any.

    Only an in-scope cache runs inside an admitted group, so only it can leave
    a process behind there; every other mode reports an empty list without
    touching ``/proc`` or the slice. The read is taken here rather than reused
    from the last poll because status is an operator asking *now*.

    Returns
    -------
    list[int]
        The uncovered kache process identifiers, empty when the mode is not
        guarded or the guard found none.
    """
    groups = supervisor.groups
    if not kache_guard.guarded(groups):
        return []
    groups.guard.observe(groups.slice_dir, kache_guard.admitted_scopes(groups))
    return groups.guard.describe()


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


def queued_requests(
    pending: cabc.Mapping[int, Pending], queue: cabc.Iterable[int], now: float
) -> list[dict[str, object]]:
    """Describe recorded waiting requests in admission queue order.

    Parameters
    ----------
    pending : Mapping[int, Pending]
        Existing requester lifecycle records, read without changing ownership.
    queue : Iterable[int]
        Admission queue identifiers in their existing order.
    now : float
        Monotonic timestamp for elapsed waiting time.

    Returns
    -------
    list[dict[str, object]]
        Existing status fields for queued identifiers which are still recorded.
    """
    return [
        {
            "request": request_id,
            "label": pending[request_id].request.label,
            "directory": pending[request_id].request.cwd,
            "waiting_seconds": round(now - pending[request_id].arrived, 1),
            "priority": pending[request_id].priority_class.value,
        }
        for request_id in queue
        if request_id in pending
    ]
