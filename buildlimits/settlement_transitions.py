"""Classify settlement reporting transitions from pure release-policy outputs.

server_release owns selection and maturity. This module compares those domain
outputs with prior intervals and assigns bounded reporting operations/reasons.
drain_guidance prepares wording and settlement_reporting delivers the report.
Classification has no I/O, cache adapter types or authority to release tokens.
"""

import typing as typ

if typ.TYPE_CHECKING:
    from buildlimits import server_release


class SettleTransition(typ.NamedTuple):
    """One aggregate settlement operation and its bounded reason."""

    operation: str
    count: int
    elapsed: float
    reason: str


class SettlementReport(typ.NamedTuple):
    """Prepared transitions independent of cache adapters."""

    current: int
    elapsed: float
    transitions: tuple[SettleTransition, ...]


def prepare_settlement(
    previous: server_release.SettleStarts,
    *,
    now: float,
    selection: server_release.Settlement | None = None,
    reason: str = "unselected",
) -> SettlementReport:
    """Compute transitions without emitting them or changing settlement state.

    Returns
    -------
    SettlementReport
        Aggregate operations and elapsed duration ready for committed reporting.
    """
    waiting = selection.since if selection else {}
    released = {group.group_id for group in selection.releases} if selection else set()
    ended = previous.keys() - waiting.keys()
    reset = ended - released
    completed = ended & released
    elapsed = max((now - previous[key] for key in completed), default=0.0)
    started = len(waiting.keys() - previous.keys())
    interrupted = max((now - previous[key] for key in reset), default=0.0)
    restart_reason = reason if selection is None else "unselected"
    transitions = (
        SettleTransition("settle_started", started, 0.0, "selected"),
        SettleTransition("settle_restarted", len(reset), interrupted, restart_reason),
    )
    if selection is not None:
        transitions += (
            SettleTransition("settle_released", len(completed), elapsed, reason),
        )
    return SettlementReport(len(waiting), elapsed, transitions)
