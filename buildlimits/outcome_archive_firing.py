"""The clock decision and state persistence one maintenance firing performs.

Every firing reads the wall clock and the boot clock together, compares them
with the baseline the last locked firing recorded, and records its own reading
once it has finished. Keeping that sequence here leaves the command module to
choose entry points and map faults, and gives both operations one definition of
when age eviction is withheld.
"""

import dataclasses as dc
import typing as typ

from buildlimits import (
    outcome_archive_clock_guard as clock_guard,
)
from buildlimits import (
    outcome_archive_clock_state as clock_state,
)
from buildlimits import outcome_archive_report_builders
from buildlimits.outcome_archive_context import ClockDecision

if typ.TYPE_CHECKING:
    import datetime as dt

    from buildlimits.outcome_archive_context import ArchiveContext, ClockComparison
    from buildlimits.outcome_archive_report import RunOptions, RunReport
    from buildlimits.outcome_segments import SegmentLayout

__all__ = ["Guarded", "classify_baseline", "guarded", "record", "record_quietly"]


@dc.dataclass(frozen=True, slots=True)
class Guarded:
    """The context one firing plans with, and the reading it must record.

    Attributes
    ----------
    context : ArchiveContext
        The context carrying the clock decision and, for a locked run, the
        suppression the decision applies.
    reading : ClockReading
        The reading recorded after a locked run finishes.
    """

    context: ArchiveContext
    reading: clock_guard.ClockReading


def guarded(
    context: ArchiveContext, selected: RunOptions, started: dt.datetime
) -> Guarded:
    """Decide whether this firing's clock reading can be trusted.

    The decision is made before the lock so every report the firing builds can
    describe it, including one that never started. A dry run reports the
    decision but does not act on it: it changes no state, so withholding a trim
    from its plan would describe a run that will not happen.

    Returns
    -------
    Guarded
        The context carrying the decision, and the reading to record after a
        locked run.
    """
    reading = clock_guard.observe(
        wall=started,
        boot_id=selected.boot_id(),
        boottime=selected.boottime(),
    )
    baseline = clock_state.read_baseline(context.layout)
    skew = clock_guard.is_skewed(baseline.reading, reading)
    comparison = _comparison(baseline.reading, reading)
    return Guarded(
        context=dc.replace(
            context,
            clock_decision=ClockDecision(
                skew=skew,
                suppress_age=skew and not selected.dry_run,
                baseline_unreadable=baseline.state == "unreadable",
                boot_state=reading.boot_state,
                comparison=comparison,
            ),
        ),
        reading=reading,
    )


def record(
    layout: SegmentLayout,
    reading: clock_guard.ClockReading,
    report: RunReport,
) -> RunReport:
    """Record one firing's clock baseline, reporting a failed write.

    A baseline that cannot be written is reported rather than hidden. The
    failure describes only the missing baseline: this firing's own work may
    already have changed the store, and the next firing may then withhold age
    eviction once more than necessary. An existing run-level reason is kept
    because the fault that stopped the run is the more useful one.

    Returns
    -------
    RunReport
        The report, with a failed baseline write recorded when it is the only
        maintenance fault.
    """
    try:
        clock_state.write_baseline(layout, reading)
    except OSError:
        return classify_baseline(report, written=False)
    return classify_baseline(report, written=True)


def classify_baseline(report: RunReport, *, written: bool) -> RunReport:
    """Return the report that describes whether the baseline was recorded.

    This is the pure half of :func:`record`: the write happens at the firing
    boundary, and the classification can be tested without a filesystem.

    Returns
    -------
    RunReport
        The report, marked failed when a failed write is the only fault.
    """
    if written:
        return report
    # The fault that stopped the run is the more useful reason, and the state
    # flag belongs to that fault; only the baseline marker is added.
    return outcome_archive_report_builders.maintenance_fault(
        report,
        maintenance=dc.replace(report.maintenance, baseline_written=False),
        reason="clock_baseline_failed",
    )


def record_quietly(layout: SegmentLayout, reading: clock_guard.ClockReading) -> bool:
    """Record the baseline for a run that is already failing.

    The report the caller builds afterwards names the fault that stopped the
    run, so this write has no result to modify; its outcome is returned so the
    report can say whether the baseline was recorded. Failing to record it
    leaves only the baseline unrecorded, because the run's own work may
    already have changed the store; it can only make the next firing more
    cautious.

    Returns
    -------
    bool
        Whether the baseline was written.
    """
    try:
        clock_state.write_baseline(layout, reading)
    except OSError:
        return False
    return True


def _comparison(
    previous: clock_guard.ClockReading | None,
    current: clock_guard.ClockReading,
) -> ClockComparison:
    """Return whether the two readings can be compared for skew.

    A baseline this code wrote can still hold a null boot identity or boot
    time, because a platform may not publish them, and a different boot
    identity restarted both clocks. In either case the guard applies no
    policy, and the report must say so rather than presenting the pair as a
    completed comparison with no skew.

    Returns
    -------
    ClockComparison
        ``compared`` when both readings carry a matching boot identity and a
        boot time, ``not_comparable`` when they do not, and ``no_baseline``
        when no baseline exists yet.
    """
    if previous is None:
        return "no_baseline"
    if clock_guard.comparable_pair(previous, current) is None:
        return "not_comparable"
    return "compared"
