"""Prepare and apply one drain release through explicit transaction phases.

server_drain owns probe timing and fault retries. This module reads the ledger
and prepares every diagnostic before commitment. It then changes ownership,
assigns captured state and delivers through drain_metrics and settlement_reporting.
Only commit invokes ledger commands; prepare is read-only and report uses
failure-isolated sink boundaries. The same synchronous ledger contract applies.
"""

import dataclasses as dc
import typing as typ

from buildlimits import (
    diagnostic_delivery,
    drain_guidance,
    drain_metrics,
    server_release,
    settlement_reporting,
    settlement_transitions,
)
from buildlimits.admission_state import GroupState
from buildlimits.journal_priority import Priority
from buildlimits.metrics import gauge_fields

if typ.TYPE_CHECKING:
    from buildlimits.admission_state import Counts
    from buildlimits.drain_ports import DrainCommandPorts, DrainReportPorts
    from buildlimits.effects import Effect
    from buildlimits.server_drain import DrainDecision, DrainState


@dc.dataclass(frozen=True, slots=True)
class PreparedRelease:
    """Capture immutable release observations before relinquishing ownership."""

    decision: DrainDecision
    settlement: settlement_transitions.SettlementReport
    lines: tuple[str | None, ...]
    release_line: str | None
    fields: dict[str, int | float | str | bool]
    counts: Counts
    was_unknown: bool
    fault: str | None
    retention_line: str | None


def prepare(
    state: DrainState, decision: DrainDecision, ports: DrainCommandPorts
) -> PreparedRelease:
    """Read and format the complete release transaction without changing state.

    Returns
    -------
    PreparedRelease
        Validated identities, projected gauges and prepared wording.
    """
    candidates = tuple(
        group
        for group in decision.releases
        if ports.ledger.groups.get(group.group_id) is group
        and group.state is GroupState.SERVER_DRAIN
    )
    validated = dc.replace(decision, releases=candidates)
    settlement = settlement_transitions.prepare_settlement(
        state.settling_since,
        now=decision.observed_at,
        selection=server_release.Settlement(candidates, decision.settling),
        reason=decision.release_reason,
    )
    counts = ports.ledger.counts()
    line, fields = _release_observation(
        validated, counts, settlement.elapsed, ports.cache_name
    )
    fault = (
        drain_guidance.retention_message(
            decision.reading, owners=decision.owners, cache_name=ports.cache_name
        )
        if decision.remaining
        else None
    )
    changed = fault != state.fault or state.kind != "live_work"
    retention_line = (
        f"{drain_guidance.FAULT_PREFIXES['live_work']}{fault}"
        if fault is not None and changed
        else None
    )
    return PreparedRelease(
        validated,
        settlement,
        drain_guidance.settlement_lines(settlement, ports.cache_name),
        line,
        fields,
        counts,
        state.load_unknown,
        fault,
        retention_line,
    )


def _release_observation(
    decision: DrainDecision, counts: Counts, elapsed: float, cache_name: str
) -> tuple[str | None, dict[str, int | float | str | bool]]:
    """Prepare the journal and projected metrics from validated release identities.

    Returns
    -------
    tuple
        Optional release line and fixed metric fields.
    """
    released = len(decision.releases)
    line = (
        drain_guidance.release_line(
            decision.reading,
            owners=decision.owners,
            released=released,
            cache_name=cache_name,
        )
        if released
        else None
    )
    fields: dict[str, int | float | str | bool] = dict(gauge_fields(counts))
    fields.update(
        held=counts.held - released,
        server_drain=counts.server_drain - released,
        released=released,
        settle_seconds=elapsed,
        settling=len(decision.settling),
        settle_reason=decision.release_reason,
    )
    return line, fields


def commit(ports: DrainCommandPorts, prepared: PreparedRelease) -> list[Effect]:
    """Reset retained age before committing the validated ledger release.

    Returns
    -------
    list[Effect]
        The token returns committed by the synchronous admission ledger.
    """
    if prepared.decision.releases:
        ports.drain_age.reset()
    return ports.ledger.release_drained(prepared.decision.releases)


def assign_state(state: DrainState, prepared: PreparedRelease) -> None:
    """Assign captured bookkeeping after commitment without invoking collaborators."""
    state.load_unknown = False
    state.attempts = 0
    state.action_kind = None
    state.journaled_action = None
    state.next_poll = 0.0
    if prepared.fault is not None:
        state.fault = prepared.fault
        state.kind = "live_work"
        state.action_kind = "live_work"
        state.fault_roots = prepared.decision.reading.active_compiles
    elif prepared.decision.settling and state.kind == "live_work":
        # Keeping the classification preserves the staleness trigger's run; a
        # query fault is not kept, because this reading answered the query.
        state.fault_roots = None
    else:
        clear_fault(state)
    state.settling_since = prepared.decision.settling


def report(ports: DrainReportPorts, prepared: PreparedRelease) -> None:
    """Deliver prepared observations, intentionally discarding rejected emissions."""
    drain_metrics.record_load_state(
        ports.metrics,
        lambda: prepared.counts,
        was_unknown=prepared.was_unknown,
        unknown=False,
    )
    retention_line = prepared.retention_line
    if retention_line is not None:
        diagnostic_delivery.deliver(
            lambda: ports.journal.write(retention_line, priority=Priority.INFO)
        )
    settlement_reporting.record_settlement(ports, prepared.settlement, prepared.lines)
    if prepared.release_line is not None:
        drain_metrics.record_release(ports, prepared.fields, prepared.release_line)


def clear_fault(state: DrainState) -> None:
    """Clear query-fault guidance while leaving settlement ownership explicit."""
    state.fault = None
    state.kind = None
    state.attempts = 0
    state.action_kind = None
    state.journaled_action = None
    state.next_poll = 0.0
    state.fault_roots = None


def report_interruption(
    ports: DrainReportPorts,
    previous: server_release.SettleStarts,
    now: float,
    *,
    cause: typ.Literal["failed", "unselected"],
) -> bool:
    """Prepare and deliver an ended interval without admission capabilities.

    Returns
    -------
    bool
        Whether all nonempty transition observations were accepted.
    """
    prepared = settlement_transitions.prepare_settlement(
        previous, now=now, reason=cause
    )
    lines = drain_guidance.settlement_lines(prepared, ports.cache_name)
    return settlement_reporting.record_settlement(ports, prepared, lines)
