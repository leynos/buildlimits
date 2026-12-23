"""Shared fakes and one driver for drain-fault tests."""

import dataclasses as dc
import typing as typ

from buildlimits import drain_faults, server_drain
from buildlimits.drain_ports import DrainFaultPorts
from buildlimits.journal_priority import Priority

if typ.TYPE_CHECKING:
    from buildlimits.cache_backend import CacheError


@dc.dataclass(slots=True)
class Journal:
    """A journal port that keeps every line and counts its writes."""

    lines: list[str] = dc.field(default_factory=list)
    priorities: list[Priority] = dc.field(default_factory=list)
    writes: int = 0

    def write(self, message: str, *, priority: Priority = Priority.INFO) -> None:
        """Keep one diagnostic line with its priority and count the write."""
        self.writes += 1
        self.lines.append(message)
        self.priorities.append(priority)


def fault_ports(journal: Journal) -> DrainFaultPorts:
    """Bundle the collaborators one fault report needs.

    Parameters
    ----------
    journal : Journal
        The journal port the report writes through.

    Returns
    -------
    DrainFaultPorts
        The clock, journal and pending-recovery collaborators.
    """
    return DrainFaultPorts(
        clock=lambda: 0.0,
        journal=journal,
        automatic_recovery_pending=lambda: False,
    )


def blank() -> tuple[server_drain.DrainState, Journal, DrainFaultPorts]:
    """Return an empty state, a fresh journal and the matching fault ports.

    Returns
    -------
    tuple[server_drain.DrainState, Journal, DrainFaultPorts]
        The state, journal and ports for one fault scenario.
    """
    journal = Journal()
    return server_drain.DrainState(), journal, fault_ports(journal)


def record_twice(error: CacheError) -> tuple[server_drain.DrainState, Journal]:
    """Report the same fault twice through one state and journal.

    Parameters
    ----------
    error : CacheError
        The probe failure to report twice.

    Returns
    -------
    tuple[server_drain.DrainState, Journal]
        The state and journal after both reports.
    """
    state, journal, ports = blank()
    drain_faults.record_fault(state, error, ports)
    drain_faults.record_fault(state, error, ports)
    return state, journal


def record(
    error: CacheError,
    journal: Journal,
) -> server_drain.DrainState:
    """Report one fault through the shared journal and return the state.

    Parameters
    ----------
    error : CacheError
        The probe failure to report.
    journal : Journal
        The journal that receives the fault line.

    Returns
    -------
    server_drain.DrainState
        The state after the report.
    """
    state = server_drain.DrainState()
    drain_faults.record_fault(state, error, fault_ports(journal))
    return state
