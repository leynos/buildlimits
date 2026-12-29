"""Observation inputs for supervisor composition.

This value groups optional injected telemetry ports for Supervisor construction.
"""

import dataclasses
import typing as typ

if typ.TYPE_CHECKING:
    from buildlimits.journal_policy import RoutineLineWriter
    from buildlimits.metrics import MetricsPort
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
        Journal writer with the stream and setting resolved by the service at
        start-up; absent writes no line. No lower layer consults the environment.
    """

    metrics: MetricsPort | None = None
    tracer: JournalTracer | None = None
    routine_lines: RoutineLineWriter | None = None
