"""The builders that classify an archive run's outcome.

Each builder produces the bounded report shape from ``outcome_archive_report``:
a dry run, a store that never settled, a run that could not start or complete,
and a run whose work succeeded but whose result could not be measured. The
clock is supplied at the boundary rather than read from a module default, so a
caller decides what instant a finish time reports.
"""

import dataclasses as dc
import typing as typ

from buildlimits.outcome_archive_report import Maintenance, RunReport, Unfinished
from buildlimits.outcome_archive_report_fields import settled_fields
from buildlimits.outcome_retention_report import RetentionLimits

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt

    from buildlimits.outcome_archive_context import ArchiveContext
    from buildlimits.outcome_archive_history import ActiveHistory
    from buildlimits.outcome_archive_run import ArchiveRun, RunOutcome
    from buildlimits.outcome_segment_inventory import Inventory

__all__ = [
    "after_work_failure",
    "dry_report",
    "maintenance_fault",
    "unfinished_report",
    "unsettled_report",
]


def dry_report(
    run: ArchiveRun,
    active: ActiveHistory,
    inventory: Inventory,
    *,
    clock: cabc.Callable[[], dt.datetime],
) -> RunReport:
    """Build the report a dry run returns without changing any file.

    The inventory and the active history are the settled pair the plan was
    built from, so the report and the plan describe one version of the store;
    reading the inventory again could count a seal between the two. An active
    file that could not be counted makes the retained totals a lower bound, so
    the inspection reports ``corrupt`` rather than claiming the history it
    could not read is empty. No state file is installed, and the report says so.

    Returns
    -------
    RunReport
        A dry-run report carrying the plan and the history it planned against.
    """
    return RunReport(
        status=(
            "ok"
            if active.has_metadata
            else (
                "unsettled"
                if active.reason in {"unreadable", "unsettled"}
                else "corrupt"
            )
        ),
        operation=run.context.operation,
        clock_skew=run.context.clock_decision.skew,
        clock_baseline_unreadable=run.context.clock_decision.baseline_unreadable,
        clock_boot_state=run.context.clock_decision.boot_state,
        clock_comparison=run.context.clock_decision.comparison,
        started_at=run.started_at,
        finished_at=clock(),
        dry_run=True,
        **settled_fields(run, inventory, active),
        maintenance=Maintenance(state_written=False, baseline_written=False),
        # The reason the active file could not be counted is the reason the
        # inspection reports ``corrupt``; leaving it out would name the status
        # without the closed fault behind it.
        reason=None if active.has_metadata else active.reason,
    )


def unsettled_report(
    started_at: dt.datetime,
    context: ArchiveContext,
    *,
    dry_run: bool = False,
) -> RunReport:
    """Build a retryable report for a store that never held still.

    The writer can keep sealing across every bounded reading, so no inventory
    and active file describe one version of the store. Reporting a plan or a
    count from any of those pairs would undercount history, so nothing is
    planned, nothing is changed, and the timer retries. The context still
    supplies the configured limits and the clock the finish time is read from,
    so a retryable report never loses the policy that will be retried.

    Returns
    -------
    RunReport
        An ``unsettled`` report with no plan.
    """
    limits = RetentionLimits.of(context.policy)
    return RunReport(
        status="unsettled",
        operation=context.operation,
        clock_skew=context.clock_decision.skew,
        clock_baseline_unreadable=context.clock_decision.baseline_unreadable,
        clock_boot_state=context.clock_decision.boot_state,
        clock_comparison=context.clock_decision.comparison,
        started_at=started_at,
        finished_at=context.clock(),
        dry_run=dry_run,
        budget_bytes=limits.max_bytes,
        limits=limits,
        maintenance=Maintenance(
            state_written=False,
            baseline_written=not dry_run,
            reason="unsettled",
        ),
    )


def unfinished_report(
    fault: Unfinished,
    context: ArchiveContext,
    *,
    dry_run: bool = False,
    baseline_written: bool = False,
) -> RunReport:
    """Build a report for a run that could not start or complete.

    The effective limits are reported even when no run happened, so a caller
    that only reads the failure document still learns the policy in force. The
    dry-run marker is carried too: an inspection that could not start changed
    no file, and its report must not read as a run that did. A locked fault may
    still have recorded this firing's clock baseline before it was reported, so
    the caller passes whether that write succeeded.

    Returns
    -------
    RunReport
        The closed failure report.
    """
    limits = RetentionLimits.of(context.policy)
    return RunReport(
        status=fault.status,
        operation=context.operation,
        clock_skew=context.clock_decision.skew,
        clock_baseline_unreadable=context.clock_decision.baseline_unreadable,
        clock_boot_state=context.clock_decision.boot_state,
        clock_comparison=context.clock_decision.comparison,
        started_at=context.now,
        finished_at=context.clock(),
        dry_run=dry_run,
        budget_bytes=limits.max_bytes,
        limits=limits,
        maintenance=Maintenance(
            state_written=False,
            baseline_written=baseline_written,
            reason=fault.reason,
        ),
        reason=fault.reason,
    )


def after_work_failure(
    run: ArchiveRun,
    outcome: RunOutcome,
    reason: str,
) -> RunReport:
    """Report a run whose result could not be measured after it did the work.

    The archives and evictions are already published, so the actions and
    failures are reported as they happened. The retained totals are unknown,
    and no state file was installed; a retry recomputes both from the disk.

    Parameters
    ----------
    run : ArchiveRun
        The plan and context this run executed; its context supplies the
        clock the finish time is read from.
    outcome : RunOutcome
        The actions and failures this run performed.
    reason : str
        The closed reason the result could not be measured.

    Returns
    -------
    RunReport
        A report that still records the work the run completed. A full
        filesystem stays retryable; every other reason is a failure.
    """
    return RunReport(
        status="no_headroom" if reason == "no_headroom" else "failed",
        operation=run.context.operation,
        clock_skew=run.context.clock_decision.skew,
        clock_baseline_unreadable=run.context.clock_decision.baseline_unreadable,
        clock_boot_state=run.context.clock_decision.boot_state,
        clock_comparison=run.context.clock_decision.comparison,
        started_at=run.started_at,
        finished_at=run.context.clock(),
        budget_bytes=run.context.policy.max_bytes,
        cutoff=run.plan.cutoff,
        plan=run.summary,
        actions=tuple(outcome.actions),
        failures=tuple(outcome.failures),
        limits=RetentionLimits.of(run.context.policy),
        maintenance=Maintenance(state_written=False, reason=reason),
        reason=reason,
    )


def maintenance_fault(
    report: RunReport, *, maintenance: Maintenance, reason: str
) -> RunReport:
    """Record one maintenance fault without discarding a primary reason.

    A state document that was installed and a fault that followed it are
    separate facts: the flag describes what happened to the maintenance step,
    while an existing classification names the fault that stopped the run.
    Only an ``ok`` report becomes a failure; an ``unsettled``, ``no_headroom``,
    ``corrupt`` or already-failed report keeps its classification and gains
    only the cleared flag.

    Parameters
    ----------
    report : RunReport
        The report the fault belongs to.
    maintenance : Maintenance
        The maintenance state with the failed step's flag cleared.
    reason : str
        The closed reason for this fault.

    Returns
    -------
    RunReport
        The report, failed only when it was otherwise successful.
    """
    if _is_classified(report):
        # The run already carries a classification, such as an unsettled
        # result or a retryable space failure. This fault only adds its own
        # flag; it does not overwrite the status or the reason.
        return dc.replace(report, maintenance=maintenance)
    return dc.replace(
        report,
        status="failed",
        reason=reason,
        maintenance=dc.replace(maintenance, reason=reason),
    )


def _is_classified(report: RunReport) -> bool:
    """Whether the report already names a classification of its own.

    Returns
    -------
    bool
        True when the status, the run-level reason or the maintenance reason
        already says what happened.
    """
    return (
        report.status != "ok"
        or report.reason is not None
        or report.maintenance.reason is not None
    )
