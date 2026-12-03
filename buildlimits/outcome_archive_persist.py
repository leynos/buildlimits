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

__all__ = ["PersistenceOutcome", "classify_persistence", "install_state"]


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
        # The floor is installed first: retiring the removal records it
        # explains can then run before the report that names the outcome.
        outcome_archive_state.write_floor(layout, floor, report)
    except OSError:
        # The archives and their evictions are real even when the state could
        # not be replaced. The floor gets its own attempt, so completed
        # deletions are not reported as gaps later.
        floor_durable = outcome_archive_state.write_floor_after_failure(
            layout, floor, report
        )
        state_written = False
    cleanup_failed = not _retire_records(
        layout, covered_floor=floor if floor_durable else None
    )
    outcome = PersistenceOutcome(
        state_written=state_written,
        floor_durable=floor_durable,
        cleanup_failed=cleanup_failed,
    )
    report = classify_persistence(report, outcome)
    try:
        outcome_archive_state.write_report(layout, report)
    except OSError:
        outcome_archive_state.write_floor_after_failure(layout, floor, report)
        report = classify_persistence(report, dc.replace(outcome, state_written=False))
    return report


@dc.dataclass(frozen=True, slots=True)
class PersistenceOutcome:
    """What the three persistence steps achieved.

    Attributes
    ----------
    state_written : bool
        Whether the floor's primary record was installed and the report may be.
    floor_durable : bool
        Whether either floor record now holds the floor.
    cleanup_failed : bool
        Whether the removal-record retirement failed.
    """

    state_written: bool
    floor_durable: bool
    cleanup_failed: bool


def classify_persistence(report: RunReport, outcome: PersistenceOutcome) -> RunReport:
    """Return the report that describes one persistence attempt.

    The classification is pure: the caller performs the writes and passes the
    outcome, so the report's flags and reasons can be tested without a
    filesystem.

    Returns
    -------
    RunReport
        The report, carrying each failed step and the primary reason.
    """
    if not outcome.floor_durable or outcome.cleanup_failed:
        report = maintenance_fault(
            report,
            maintenance=dc.replace(report.maintenance, markers_cleared=False),
            reason="marker_cleanup_failed",
        )
    if not outcome.state_written:
        report = _state_write_failed(report)
    return report


def _retire_records(
    layout: SegmentLayout,
    *,
    covered_floor: int | None,
) -> bool:
    """Retire the removal records a durable floor explains.

    The state is already installed here, so a failure to retire the records is
    not turned into a retry of the whole run: the records are left for the next
    firing and the report says they were not retired.

    Parameters
    ----------
    layout : SegmentLayout
        The store's segment layout.
    covered_floor : int | None
        The floor a durable record holds, or None when neither the primary nor
        the pending record could be installed.

    Returns
    -------
    bool
        True when the records were retired or nothing needed retiring.
    """
    try:
        _clear_removal_markers(layout, covered_floor)
    except OSError:
        return False
    return covered_floor is not None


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
