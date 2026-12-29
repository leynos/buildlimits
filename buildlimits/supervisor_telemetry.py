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
        emitter's counters when metrics are also absent.
    """

    metrics: MetricsPort | None = None
    tracer: JournalTracer | None = None
    routine_lines: RoutineLineWriter | None = None
    metrics_summary: MetricsSummaryPort | None = None


def metric_ports(
    telemetry: SupervisorTelemetry,
) -> tuple[MetricsPort, MetricsSummaryPort | None]:
    """Resolve the event emitter and its optional readable loss counters.

    Returns
    -------
    tuple[MetricsPort, MetricsSummaryPort | None]
        The event emitter and its matching summary provider, when available.

    Examples
    --------
    >>> event_port, summary_port = metric_ports(SupervisorTelemetry())
    >>> event_port is summary_port
    True
    """
    if telemetry.metrics is not None:
        return telemetry.metrics, telemetry.metrics_summary
    metrics = Metrics()
    summary = telemetry.metrics_summary
    return metrics, summary if summary is not None else metrics
