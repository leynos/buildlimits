"""Compose observation ports into one supervisor instance.

SupervisorTelemetry carries metrics, summary, tracing and routine-line ports.
Supervisor obtains its metric emitter and summary reader through metric_ports,
keeping transport construction outside its admission decisions.
"""

import dataclasses
import typing as typ

from buildlimits.metrics import Metrics, MetricsPort, MetricsSummaryPort

if typ.TYPE_CHECKING:
    from buildlimits.journal_policy import RoutineLineWriter
    from buildlimits.tracing import JournalTracer


@dataclasses.dataclass(frozen=True, slots=True)
class SupervisorTelemetry:
    """Observation ports shared by one supervisor instance.

    Attributes
    ----------
    metrics : MetricsPort | None
        Event metrics; absent selects the no-op-safe default transport.
    tracer : JournalTracer | None
        Operation spans; absent disables tracing for embedded use and tests.
    routine_lines : RoutineLineWriter | None
        The journal writer, holding the resolved routine-line setting and the
        stream it governs; absent writes no routine line. The service entry
        point resolves it from the start-up environment and passes it here, so
        nothing below it consults the environment.
    metrics_summary : MetricsSummaryPort | None
        Read-only loss counters for the same emitter; absent uses the built-in
        emitter's counters when metrics are absent. A concrete Metrics emitter
        supplies its own counters. Custom emit-only ports may omit a summary.
    """

    metrics: MetricsPort | None = None
    tracer: JournalTracer | None = None
    routine_lines: RoutineLineWriter | None = None
    metrics_summary: MetricsSummaryPort | None = None


class MetricPorts(typ.NamedTuple):
    """The emitter and its optional summary selected together at composition."""

    emitter: MetricsPort
    summary: MetricsSummaryPort | None


def metric_ports(
    telemetry: SupervisorTelemetry,
) -> MetricPorts:
    """Resolve the event emitter and its optional readable loss counters.

    Returns
    -------
    MetricPorts
        The event emitter and its matching summary provider, when available.

    Examples
    --------
    >>> event_port, summary_port = metric_ports(SupervisorTelemetry())
    >>> event_port is summary_port
    True
    """
    if telemetry.metrics is not None:
        emitter = telemetry.metrics
        summary = emitter if isinstance(emitter, Metrics) else telemetry.metrics_summary
        return MetricPorts(emitter, summary)
    metrics = Metrics()
    return MetricPorts(metrics, metrics)
