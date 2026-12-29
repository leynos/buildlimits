"""The dependency bundle one request table reports its work through.

:class:`RequestObservation` carries the optional collaborators a
:class:`buildlimits.requesters.Requests` table uses. ``metrics`` is the
failure-isolated :class:`buildlimits.metrics.MetricsPort` that records terminal
outcomes. ``lines`` is the :class:`buildlimits.journal_policy.RoutineLineWriter`
that writes the supervisor's journal lines.
:class:`buildlimits.supervisor.Supervisor` builds the bundle and ``Requests``
receives it. An absent field uses the default the class documentation describes,
so a caller supplies only what it wants to observe.
"""

import dataclasses
import functools
import typing as typ

from buildlimits.metrics_schema import MAX_COUNTER
from buildlimits.proxy_notes import (
    PROXY_ID_VARIABLE,
    decode_proxy_sample,
    proxy_sample_fields,
    retry_identity,
)
from buildlimits.proxy_observation import ProxyObservations, ProxySample

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.journal_policy import RoutineLineWriter
    from buildlimits.metrics import MetricsPort


@dataclasses.dataclass(frozen=True, slots=True)
class RequestObservation:
    """The observation points one request table reports to.

    Parameters
    ----------
    proxy : ProxyObservations
        Injected proxy observation collector with a fresh default per bundle.
    metrics : MetricsPort | None
        Injected failure-isolated metric emitter; absent uses the default
        transport.
    lines : RoutineLineWriter | None
        The supervisor's journal writer, holding the resolved setting and the
        stream it governs; absent writes no routine line, which is the
        operator default.
    """

    proxy: ProxyObservations = dataclasses.field(
        default_factory=functools.partial(
            ProxyObservations, counter_ceiling=MAX_COUNTER
        )
    )
    metrics: MetricsPort | None = None
    lines: RoutineLineWriter | None = None


def observe_proxy(
    proxy: ProxyObservations, metrics: MetricsPort, env: cabc.Mapping[str, str]
) -> None:
    """Report a decoded lookup without warning output on the admission path.

    Parameters
    ----------
    proxy : ProxyObservations
        The injected supervisor-lifetime observation collector.
    metrics : MetricsPort
        The validating metric delivery boundary.
    env : Mapping[str, str]
        Notes decoded from a complete compile declaration.
    """
    sample = record_proxy_sample(proxy, env)
    if sample is not None:
        fields = proxy_sample_fields(sample)
        metrics.emit("proxy_lookup", warn_on_loss=False, **fields)


def record_proxy_sample(
    proxy: ProxyObservations, env: cabc.Mapping[str, str]
) -> ProxySample | None:
    """Record one valid decoded sample in the observation collector.

    Returns
    -------
    ProxySample | None
        Accepted sample, or None for absent, invalid or repeated notes.
    """
    note = decode_proxy_sample(env)
    if note is None or not proxy.receive(
        note, retry_identity(env.get(PROXY_ID_VARIABLE, ""))
    ):
        return None
    return note
