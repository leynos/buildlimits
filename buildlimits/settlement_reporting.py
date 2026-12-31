"""Deliver prepared settlement transitions through narrow diagnostic capabilities.

settlement_transitions classifies operations and drain_guidance prepares wording.
This module maps those prepared values to metrics and journal calls. It cannot
probe cache work, inspect admission or change settlement state.
"""

import typing as typ

from buildlimits.diagnostic_delivery import deliver
from buildlimits.journal_priority import Priority

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits import settlement_transitions
    from buildlimits.drain_ports import DrainReportPorts


def record_settlement(
    ports: DrainReportPorts,
    prepared: settlement_transitions.SettlementReport,
    lines: cabc.Sequence[str | None],
) -> bool:
    """Deliver prepared transitions, discarding rejected emissions.

    Returns
    -------
    bool
        Whether both sinks accepted every nonempty transition.
    """
    accepted = True
    for transition, line in zip(prepared.transitions, lines, strict=True):
        accepted = _settle_event(ports, prepared.current, transition, line) and accepted
    return accepted


def _settle_event(
    ports: DrainReportPorts,
    current: int,
    change: settlement_transitions.SettleTransition,
    line: str | None,
) -> bool:
    """Deliver to independent sinks, discarding rejected emissions.

    Returns
    -------
    bool
        Whether both deliveries succeeded, including an empty transition.
    """
    operation, count, elapsed, reason = change
    if count == 0:
        return True
    metric_ok = deliver(
        lambda: ports.metrics.emit(
            "server_drain_settle",
            **{operation: count},
            settle_seconds=elapsed,
            settling=current,
            settle_reason=reason,
        )
    )
    journal_ok = line is not None and deliver(
        lambda: ports.journal.write(line, priority=Priority.INFO)
    )
    return metric_ok and journal_ok
