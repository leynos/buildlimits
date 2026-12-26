"""Project one turn of application observations without consulting the host."""

import copy
import dataclasses as dc
import typing as typ

from buildlimits import admission_readiness
from buildlimits.priority_policy import PriorityClass

if typ.TYPE_CHECKING:
    from buildlimits.admission_state import Counts
    from buildlimits.recovery_outlook import RecoverySnapshot


@dc.dataclass(frozen=True, slots=True)
class Waiting:
    """A retained request, without its sockets or descriptors."""

    request: int
    label: str
    directory: str
    arrived: float
    priority: PriorityClass


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class Compiler:
    """The visible portion of a group, including any surviving metadata."""

    group: str
    state: str
    cached: bool
    metadata_available: bool
    label: object
    directory: object
    admitted: float | None


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class Pool:
    """Configured resource and observed ledger, never a speculative acquisition."""

    counts: Counts
    device: str | None
    backend: typ.Literal["local", "guildmaster"] | None = None


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class Cache:
    """Cache availability and the latest drain diagnostics."""

    mode: str
    enabled: bool
    strays: tuple[int, ...]
    fault: str | None
    kind: str | None
    attempts: int
    action: str | None
    fallback: bool


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class Snapshot:
    """One ledger observation and independently sampled diagnostic sections."""

    pool: Pool
    cache: Cache
    recovery: RecoverySnapshot
    healthy: bool
    closing: bool
    restarting: bool
    stop_stage: str
    health_reason: str | None
    queued: tuple[Waiting, ...]
    groups: tuple[Compiler, ...]
    descriptors: dict[str, int | None]
    outcomes: dict[str, object] | None = None
    retention: dict[str, object] | None = None


def _admission(snapshot: Snapshot) -> dict[str, object]:
    """Classify typed facts, retaining queue counts even without metadata.

    Returns
    -------
    dict[str, object]
        Readiness and bounded operational counts.
    """
    counts = snapshot.pool.counts
    recovery = snapshot.recovery
    readiness = admission_readiness.classify(
        admission_readiness.ReadinessFacts(
            healthy=snapshot.healthy,
            closing=snapshot.closing,
            counts=counts,
            drain_fault_kind=snapshot.cache.kind,
            recovery_automatic=recovery.outlook.automatic,
            recovery_phase=recovery.state.phase,
            recovery_attempts=recovery.state.attempts,
            recovery_pending=recovery.outlook.pending,
        )
    )
    gating = sum(item.priority == PriorityClass.GATING for item in snapshot.queued)
    return {
        "state": readiness.state,
        "ready": readiness.ready,
        "reason": readiness.reason,
        "running": counts.running,
        "draining": counts.draining,
        "server_drain": counts.server_drain,
        "queued": counts.queued,
        "queued_gating": gating,
        "queued_ordinary": len(snapshot.queued) - gating,
    }


def project(snapshot: Snapshot) -> dict[str, object]:
    """Build fresh JSON data, e.g. for status_render.render(project(sample)).

    Returns
    -------
    dict[str, object]
        A detached document in ledger order, with absent optional sections
        omitted and unknown observations preserved.
    """
    pool = snapshot.pool
    cache = snapshot.cache
    now = snapshot.recovery.now
    document: dict[str, object] = {
        "capacity": pool.counts.capacity,
        "held": pool.counts.held,
        "healthy": snapshot.healthy,
        "restarting": snapshot.restarting,
        "stop_stage": snapshot.stop_stage,
        "health_reason": snapshot.health_reason,
        "drain_fault": cache.fault,
        "drain_fault_kind": cache.kind,
        "drain_attempts": cache.attempts,
        "recovery_action": cache.action,
        "recovery_action_is_fallback": cache.fallback,
        "device": pool.device,
        "cache_mode": cache.mode,
        "caching": cache.enabled,
        "stray_kache_processes": list(cache.strays),
        "cache_recovery": snapshot.recovery.document(),
        "admission": _admission(snapshot),
        "queued": [
            {
                "request": item.request,
                "label": item.label,
                "directory": item.directory,
                "waiting_seconds": round(now - item.arrived, 1),
                "priority": item.priority.value,
            }
            for item in snapshot.queued
        ],
        "groups": [
            {
                "group": group.group,
                "state": group.state,
                "cached": group.cached,
                "metadata_available": group.metadata_available,
                "label": group.label,
                "directory": group.directory,
                "running_seconds": None
                if group.admitted is None
                else round(now - group.admitted, 1),
            }
            for group in snapshot.groups
        ],
        "descriptors": snapshot.descriptors.copy(),
    }
    if pool.backend is not None:
        local = pool.backend == "local"
        document.update(
            pool_backend=pool.backend,
            pool_scope="supervisor" if local else "shared",
            capacity_source="enforced" if local else "configured",
        )
    if snapshot.outcomes is not None:
        document["cache_outcomes"] = copy.deepcopy(snapshot.outcomes)
    if snapshot.retention is not None:
        document["retention"] = copy.deepcopy(snapshot.retention)
    return document
