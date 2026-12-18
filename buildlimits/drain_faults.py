"""Classify and report one failed drain check.

A failed cache reading becomes a fault kind, a deduplicated journal line and,
once the retry budget is spent, operator guidance. This module owns that
report so :mod:`buildlimits.server_drain` keeps the release policy and the
status predicates stay read-only. The retry budget lives here because it is
the fault report's own backoff.
"""

import typing as typ

from buildlimits import drain_status
from buildlimits.cache_backend import CacheError, LiveCacheWorkError
from buildlimits.drain_guidance import FAULT_PREFIXES, classify, journal_prefix
from buildlimits.journal_priority import Priority

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.drain_ports import DrainFaultPorts, JournalPort
    from buildlimits.server_drain import DrainState

DRAIN_FAILURE_LIMIT = 8
DRAIN_RETRY_SECONDS = 30.0


def record_fault(
    state: DrainState,
    error: CacheError,
    fault_ports: DrainFaultPorts,
) -> None:
    """Keep unknown work accounted for and deduplicate drain diagnostics.

    Parameters
    ----------
    state : DrainState
        The probe's mutable bookkeeping, updated in place.
    error : CacheError
        The probe failure that retained the tokens.
    fault_ports : DrainFaultPorts
        The clock, journal and recovery outlook the report needs.
    """
    kind = classify(error)
    retained = kind == "live_work"
    detail = ascii(str(error)[:400])[1:-1]
    fault = f"retained detached work: {detail}" if retained else detail
    state.attempts += 1
    changed = fault != state.fault or kind != state.kind
    state.fault = fault
    state.kind = kind
    match error:
        case LiveCacheWorkError(roots=roots):
            state.fault_roots = roots
        case _:
            state.fault_roots = None
    if changed:
        fault_ports.journal.write(
            f"{FAULT_PREFIXES[kind]}{fault}", priority=Priority.WARNING
        )
    if state.attempts >= DRAIN_FAILURE_LIMIT:
        state.next_poll = fault_ports.clock() + DRAIN_RETRY_SECONDS
        state.action_kind = kind
        _journal_recovery_action(
            state,
            is_pending=fault_ports.automatic_recovery_pending,
            journal=fault_ports.journal,
        )


def _journal_recovery_action(
    state: DrainState,
    *,
    is_pending: cabc.Callable[[], bool],
    journal: JournalPort,
) -> None:
    """Journal the guidance once per wording, not once per retry."""
    action = drain_status.recovery_action(state, is_pending=is_pending)
    if action is None or action == state.journaled_action:
        return
    state.journaled_action = action
    is_fallback = drain_status.recovery_action_is_fallback(state, is_pending=is_pending)
    # A fallback only asks the operator to wait for the pending automatic
    # recovery; the mandatory wording is the one that needs somebody to act.
    journal.write(
        f"{journal_prefix(is_fallback=is_fallback)}: {action}",
        priority=Priority.WARNING if is_fallback else Priority.ERR,
    )
