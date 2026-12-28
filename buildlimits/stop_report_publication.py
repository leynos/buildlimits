"""Write stop reports to independent journal and metric sinks.

The command unit supplies both writers. Each sink is attempted independently;
its bounded failure result lets the command record a diagnostic without
embedding exception messages or request identifiers.
"""

import dataclasses as dc
import typing as typ

from buildlimits import stop_report_policy

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.stop_watch import StopStage


@dc.dataclass(frozen=True, slots=True)
class RenderedReport:
    """The policy output ready for journal and metric publication."""

    stage: StopStage
    seconds: float
    line: str


def publish(
    report: RenderedReport,
    journal_writer: cabc.Callable[..., None],
    metric: cabc.Callable[..., object],
) -> tuple[type[OSError], ...]:
    """Attempt each sink and return the OSError classes for failed writes.

    Returns
    -------
    tuple[type[OSError], ...]
        One ``OSError`` class per failed sink, with no exception text retained.
    """
    failures: list[type[OSError]] = []
    try:
        journal_writer(
            report.line, priority=stop_report_policy.priority_for(report.stage)
        )
    except OSError as error:
        failures.append(type(error))
    try:
        metric(
            "stop_progress",
            stop_stage=report.stage.value,
            stop_seconds=report.seconds,
        )
    except OSError as error:
        failures.append(type(error))
    return tuple(failures)
