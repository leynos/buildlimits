"""The narrow ports the server-drain policy reads and commands.

The drain command and its status predicates need a handful of members from the
supervisor's watch: the cache reader, the admission ledger, the metric and
journal ports, the clock, the retained age, the mode name and the mutable
drain state. These protocols name that surface, so a caller can satisfy it
with a small test double instead of constructing the whole
:class:`buildlimits.server_watch.ServerWatch`.
"""

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission import Admission
    from buildlimits.cache_backend import DetachedCacheBackend
    from buildlimits.drain_metrics import DrainMetrics
    from buildlimits.metrics import MetricsPort
    from buildlimits.recovery_starvation import RetainedDrainAge
    from buildlimits.server_drain import DrainState


class DrainStatusPort(typ.Protocol):
    """What the drain status predicates read."""

    drain: DrainState
    automatic_recovery_pending: cabc.Callable[[], bool]


class DrainCommandPort(DrainStatusPort, typ.Protocol):
    """What the drain command and its helpers read and write.

    The protocol names the whole dependency surface of
    :func:`release_drained_tokens`, so a reader or a test can satisfy it
    without constructing the supervisor's full :class:`ServerWatch`.
    """

    server: DetachedCacheBackend
    admission: Admission
    metrics: MetricsPort
    drain_metrics: DrainMetrics
    clock: cabc.Callable[[], float]
    drain_age: RetainedDrainAge
    cache_mode: str
