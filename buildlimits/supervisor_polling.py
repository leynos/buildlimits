"""Poll supervisor services and deliver pool grants into admission.

The event loop invokes periodic checks in server, pool, then cache order.
``PoolDelivery`` samples cache permission before a grant reaches admission.
If that observation fails, it reports the health fault and returns the grant
as ``UNOBSERVED`` so the unassigned token is not lost. The drain loop retains
authority over admission effects and terminal pool failures.
"""

import dataclasses as dc
import typing as typ

from buildlimits import admission as domain
from buildlimits import kache_guard
from buildlimits.pool_port import PoolFailure, Token
from buildlimits.server_watch import ServerWatch
from buildlimits.supervisor_label_polling import poll_labels

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.pool_port import PoolEvent, PoolPort
    from buildlimits.supervisor import Supervisor

SERVER_POLL_SECONDS = 1.0
HEALTH_POLL_SECONDS = 2.0
CACHE_POLL_SECONDS = 5.0


def poll_services(supervisor: Supervisor, now: float) -> None:
    """Apply due server, pool and cache checks in their established order.

    Parameters
    ----------
    supervisor : Supervisor
        Event-loop owner with admission effects and periodic deadlines.
    now : float
        Single monotonic sample taken after compiler-group recovery.
    """
    _poll_server(supervisor, now)
    _poll_pool(supervisor, now)
    _poll_cache(supervisor, now)
    poll_labels(supervisor.groups.labels)
    supervisor.outcomes.on_tick(now)


def _poll_server(supervisor: Supervisor, now: float) -> None:
    """Check accounted server drains before allowing health or cache transitions."""
    if now >= supervisor._next_server_poll:
        supervisor._next_server_poll = now + SERVER_POLL_SECONDS
        # The drain probe keeps sole authority to return a server-drain token,
        # and it reads the cache's state before recovery can ask for a stop.
        # Recovery therefore runs afterwards: a token that this poll can
        # account for is returned without stopping a cache that is idle.
        supervisor._apply(supervisor.server.release_drained_tokens())
        supervisor.recovery.tick(now)


def _poll_pool(supervisor: Supervisor, now: float) -> None:
    """Treat an invalid or unobservable pool budget as an unhealthy transition."""
    if now < supervisor._next_health_poll:
        return
    supervisor._next_health_poll = now + HEALTH_POLL_SECONDS
    pool: PoolPort | None = supervisor.pool
    if pool is None:
        return
    try:
        budget_is_valid = pool.budget_is_valid()
    except OSError as error:
        failure_reason = f"{supervisor.settings.device} identity check failed: {error}"
    else:
        if budget_is_valid:
            return
        failure_reason = (
            "the local pool budget is no longer usable"
            if supervisor.settings.pool_backend == "local"
            else f"{supervisor.settings.device} was replaced"
        )
    if supervisor.admission.healthy:
        supervisor.emit_metric("pool_failure", operation="device")
    supervisor._unhealthy(failure_reason)


def _poll_cache(supervisor: Supervisor, now: float) -> None:
    """Refresh cache readiness and the stray-process guard.

    The guard runs on this cadence rather than the one-second server poll
    because it reads every scope in the slice: a stray is a report, and a
    report half a minute late is the same report.
    """
    if now >= supervisor._next_cache_poll:
        supervisor._next_cache_poll = now + CACHE_POLL_SECONDS
        supervisor.server.refresh_cache_mode()
        kache_guard.refresh_guard(supervisor.groups)


class _PoolMetric(typ.Protocol):
    """Record a pool failure with a bounded operation label."""

    def __call__(self, event: str, /, *, operation: str) -> object:
        """Count an operation failure, for example a failed pool read."""
        ...


@dc.dataclass(frozen=True, slots=True)
class PoolDelivery:
    """Only the observations and effects needed to dispatch pool events."""

    admission: domain.Admission
    server: ServerWatch
    apply: cabc.Callable[[list[domain.Effect]], None]
    metric: _PoolMetric
    unhealthy: cabc.Callable[[str], None]


def deliver(delivery: PoolDelivery, token: bytes) -> None:
    """Sample permission before dequeueing, preserving ownership on failure."""
    try:
        permitted = ServerWatch.cache_allowed(delivery.server)
    except Exception as error:  # ruff: ignore[catch-exception-or-base-exception] - any observer failure closes admission.
        # No request owns this grant yet. Health effects may fail while
        # refusing a requester or terminating another group, so return this
        # unassigned grant even when that failure propagates to the drain loop.
        delivery.metric("pool_failure", operation="cache_permission")
        try:
            delivery.unhealthy(
                "cache permission observation failed: " + type(error).__name__
            )
        finally:
            effects = delivery.admission.token_arrived(
                token, cache_permitted=domain.CachePermission.UNOBSERVED
            )
            delivery.apply(effects)
        return
    delivery.apply(
        delivery.admission.token_arrived(
            token, cache_permitted=domain.CachePermission.observed(allowed=permitted)
        )
    )


def collect_pool(supervisor: Supervisor) -> None:
    """Dispatch whatever the pool has granted or failed to grant."""
    if supervisor.pool is None:
        return
    delivery = PoolDelivery(
        supervisor.admission,
        supervisor.server,
        supervisor._apply,
        supervisor.emit_metric,
        supervisor._unhealthy,
    )
    pool_events(delivery, supervisor.pool.collect_grants())


def pool_events(delivery: PoolDelivery, events: list[PoolEvent]) -> None:
    """Feed tokens and pool failures into admission."""
    for event in events:
        match event:
            case Token(value=value):
                deliver(delivery, value)
            case PoolFailure(reason=reason):
                delivery.metric("pool_failure", operation="read")
                delivery.unhealthy(reason)
