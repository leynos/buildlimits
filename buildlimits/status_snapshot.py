"""Project typed supervisor observations into status documents.

The ``status.sample`` adapter captures one monotonic instant in ``Snapshot``
using ``admission_state.Counts``, ``recovery_outlook.RecoverySnapshot`` and
the observation values defined here. ``status.describe`` calls ``project``
to turn that snapshot into JSON-compatible values. Each projection creates
fresh mutable containers, including nested diagnostic values, so consumers
cannot change the snapshot or a later document by editing a report.

For example, supplied local pool observations add ``pool_backend=local`` and
``capacity_source=enforced``, while legacy observations without a backend
omit those fields. This module reads no host resources and changes no policy.
"""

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
    label: str | None
    directory: str | None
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
    stray_source: typ.Literal["last_guard_poll", "unavailable"] | None = None

    def stray_fields(self) -> dict[str, object]:
        """Project bounded guard observations without implying a complete scan.

        Returns
        -------
        dict[str, object]
            Observed processes and, for guarded caches, their provenance.

        Examples
        --------
        An unpolled guard reports an unavailable source and incomplete data.
        """
        fields: dict[str, object] = {"stray_kache_processes": list(self.strays)}
        if self.stray_source is not None:
            fields["stray_kache_observation_complete"] = False
            fields["stray_kache_observation_source"] = self.stray_source
        return fields


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class Lifecycle:
    """Supervisor health and stop stage at the observation instant."""

    healthy: bool
    closing: bool
    restarting: bool
    stop_stage: str
    health_reason: str | None


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class Diagnostics:
    """Independent host and store observations excluded from readiness."""

    descriptors: dict[str, int | None]
    outcomes: dict[str, object] | None = None
    retention: dict[str, object] | None = None


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class Snapshot:
    """One ledger observation and independently sampled diagnostic sections."""

    pool: Pool
    cache: Cache
    recovery: RecoverySnapshot
    lifecycle: Lifecycle
    queued: tuple[Waiting, ...]
    groups: tuple[Compiler, ...]
    diagnostics: Diagnostics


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
            healthy=snapshot.lifecycle.healthy,
            closing=snapshot.lifecycle.closing,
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
        "healthy": snapshot.lifecycle.healthy,
        "restarting": snapshot.lifecycle.restarting,
        "stop_stage": snapshot.lifecycle.stop_stage,
        "health_reason": snapshot.lifecycle.health_reason,
        "drain_fault": cache.fault,
        "drain_fault_kind": cache.kind,
        "drain_attempts": cache.attempts,
        "recovery_action": cache.action,
        "recovery_action_is_fallback": cache.fallback,
        "device": pool.device,
        "cache_mode": cache.mode,
        "caching": cache.enabled,
        **cache.stray_fields(),
        "cache_recovery": recovery_document(snapshot.recovery),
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
        "descriptors": snapshot.diagnostics.descriptors.copy(),
    }
    document.update(_pool_metadata(pool))
    if snapshot.diagnostics.outcomes is not None:
        document["cache_outcomes"] = copy.deepcopy(snapshot.diagnostics.outcomes)
    if snapshot.diagnostics.retention is not None:
        document["retention"] = copy.deepcopy(snapshot.diagnostics.retention)
    return document


def recovery_document(snapshot: RecoverySnapshot) -> dict[str, object]:
    """Render recovery read-model values in the status presentation layer.

    Returns
    -------
    dict[str, object]
        Recovery details using the stable status keys and three-decimal times.
    """
    wait = snapshot.outlook.opens_in
    state = snapshot.state
    now = snapshot.now
    return {
        "phase": state.phase,
        "attempts": state.attempts,
        "last_fault": (
            None if snapshot.diagnostic_text is None else snapshot.diagnostic_text[:400]
        ),
        "retry_in": round(max(0.0, state.next_action - now), 3),
        "cooling_for": round(max(0.0, state.cooling - now), 3),
        "roots_waited": round(state.roots_waited(now), 3),
        "automatic": snapshot.outlook.automatic,
        "opens_in": None if wait is None else round(wait, 3),
        "pending": snapshot.outlook.pending,
    }


def _pool_metadata(pool: Pool) -> dict[str, str]:
    """Describe the capacity contract only for pools with a known backend.

    Returns
    -------
    dict[str, str]
        Backend, scope and capacity provenance, or no fields for legacy pools.

    Examples
    --------
    A local pool reports supervisor scope and enforced capacity.
    """
    if pool.backend is None:
        return {}
    local = pool.backend == "local"
    return {
        "pool_backend": pool.backend,
        "pool_scope": "supervisor" if local else "shared",
        "capacity_source": "enforced" if local else "configured",
    }
