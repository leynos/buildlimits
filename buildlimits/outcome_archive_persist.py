"""Installing the floor, the removal records and the report of one run.

The state of a completed run is three documents in a fixed order. The floor is
installed first, because it is what proves a deletion happened; the removal
records it explains are retired next, and only then is the report written, so
the persisted document describes the outcome including a cleanup fault. Keeping
that order in one module leaves the executor to plan and perform only.
"""

import dataclasses as dc
import typing as typ

from buildlimits import outcome_archive_state, outcome_segment_removed
from buildlimits.outcome_archive_report_builders import maintenance_fault

if typ.TYPE_CHECKING:
    from buildlimits.outcome_archive_context import ArchiveContext
    from buildlimits.outcome_archive_report import RunReport
    from buildlimits.outcome_segments import SegmentLayout

__all__ = ["install_state"]


def install_state(context: ArchiveContext, floor: int, report: RunReport) -> RunReport:
    """Persist the floor, retire the records it explains and write the report.

    The floor is written first. When neither its primary nor its pending record
    can hold it, the removal records are kept for the next firing: nothing
    durable explains the deletion, and a marker is the only evidence left.
    Retiring the records then runs before the report is written, so a cleanup
    fault reaches the persisted document.

    Parameters
    ----------
    context : ArchiveContext
        The run's layout, policy and moment.
    floor : int
        The floor the run's deletions imply.
    report : RunReport
        The completed run's report.

    Returns
    -------
    RunReport
        The report, marked failed when a state or cleanup write failed.
    """
    layout = context.layout
    state_written = True
    floor_durable = True
    try:
        outcome_archive_state.write_floor(layout, floor, report)
    except OSError:
        # The archives and their evictions are real even when the state could
        # not be replaced. The floor gets its own attempt, so completed
        # deletions are not reported as gaps later.
        floor_durable = outcome_archive_state.write_floor_after_failure(
            layout, floor, report
        )
        state_written = False
    report = _retire_records(
        layout, report, covered_floor=floor if floor_durable else None
    )
    if not state_written:
        report = _state_write_failed(report)
    try:
        outcome_archive_state.write_report(layout, report)
    except OSError:
        outcome_archive_state.write_floor_after_failure(layout, floor, report)
        report = _state_write_failed(report)
    return report


def _retire_records(
    layout: SegmentLayout,
    report: RunReport,
    *,
    covered_floor: int | None,
) -> RunReport:
    """Retire the removal records a durable floor explains, reporting a fault.

    The state is already installed here, so a failure to retire the records is
    not turned into a retry of the whole run: the records are left for the next
    firing and the report says they were not retired. An existing run-level
    reason is kept, because the fault that stopped the run is the more useful
    one.

    Parameters
    ----------
    layout : SegmentLayout
        The store's segment layout.
    report : RunReport
        The completed run's report.
    covered_floor : int | None
        The floor a durable record holds, or None when neither the primary nor
        the pending record could be installed.

    Returns
    -------
    RunReport
        The report, marked failed when record retirement is the only fault.
    """
    try:
        _clear_removal_markers(layout, covered_floor)
    except OSError:
        return maintenance_fault(
            report,
            maintenance=dc.replace(report.maintenance, markers_cleared=False),
            reason="marker_cleanup_failed",
        )
    return report


def _clear_removal_markers(layout: SegmentLayout, covered_floor: int | None) -> None:
    """Remove the removal records a durable floor explains.

    Only a floor the store can prove is passed here. When both floor records
    refused the write, nothing records the deletions and the markers are the
    only evidence left, so they are kept for the next firing.
    """
    if covered_floor is not None:
        outcome_segment_removed.clear_covered(layout.archive_dir, covered_floor)


def _state_write_failed(report: RunReport) -> RunReport:
    """Mark a report whose state document could not be installed.

    Returns
    -------
    RunReport
        The report with the closed state-write fault recorded.
    """
    return dc.replace(
        report,
        status="failed",
        reason="state_write_failed",
        maintenance=dc.replace(
            report.maintenance,
            state_written=False,
            reason="state_write_failed",
        ),
    )
