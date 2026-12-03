"""Planning and executing one maintenance run under the archive lock.

The command module decides which operation a firing performs and maps its
faults to a closed report. This module owns what happens once that decision is
made: it reads one consistent store version, plans from it, performs the plan,
writes the state, and measures the result. It never decides whether a run may
start, so the lock and process-status contract stay in one place.
"""

import dataclasses as dc
import typing as typ

from buildlimits import (
    outcome_archive_cleanup,
    outcome_archive_evict,
    outcome_archive_firing,
    outcome_archive_fs,
    outcome_archive_lock,
    outcome_archive_retain,
    outcome_archive_run,
    outcome_archive_settled,
    outcome_archive_state,
    outcome_segment_inventory,
    outcome_segment_removed,
    outcome_segment_state,
    outcome_segments,
)
from buildlimits.outcome_archive_budget import UnknownActiveHistoryError
from buildlimits.outcome_archive_fs import is_proven_absent
from buildlimits.outcome_archive_history import SettledStore
from buildlimits.outcome_archive_persist import install_state
from buildlimits.outcome_archive_plan import PlanInputs, PlanSummary, plan_run
from buildlimits.outcome_archive_report_builders import dry_report, unsettled_report
from buildlimits.outcome_archive_unmeasured import unmeasured_after_work
from buildlimits.outcome_sealed_trim import remove_sealed_files

if typ.TYPE_CHECKING:
    import datetime as dt

    from buildlimits import outcome_archive_clock_guard as clock_guard
    from buildlimits.outcome_archive_context import ArchiveContext
    from buildlimits.outcome_archive_history import ActiveHistory
    from buildlimits.outcome_archive_plan import Plan
    from buildlimits.outcome_archive_report import RunReport
    from buildlimits.outcome_segment_inventory import Inventory
    from buildlimits.outcome_segments import SegmentLayout

__all__ = ["execute_locked", "inspect"]


def inspect(context: ArchiveContext, started: dt.datetime) -> RunReport:
    """Plan and report one dry run without changing any file.

    Returns
    -------
    RunReport
        The settled dry-run report, or a retryable result when the writer kept
        moving across every reading.
    """
    plan, active, inventory, settled = _plan(context)
    if not settled:
        return unsettled_report(started, context, dry_run=True)
    return dry_report(
        _archive_run(context, plan), active, inventory, clock=context.clock
    )


def execute_locked(
    context: ArchiveContext,
    started: dt.datetime,
    reading: clock_guard.ClockReading,
) -> RunReport:
    """Plan and execute one run while its lock is held.

    Another archiver may have changed the store while this process waited for
    the lock, so the plan is built from what is on disk now rather than from a
    pre-lock inventory. A plan built from a torn pair would count neither the
    sealed copy nor its active rows, so nothing is changed and the run reports
    a retryable result instead.

    Every return records this firing's clock baseline, because the guard
    withholds age eviction only for the firing that met the jump. A failure to
    record it is reported and leaves the run's completed work untouched; the
    next firing then withholds age eviction once more than it needed to.

    Returns
    -------
    RunReport
        The completed run's report.
    """
    plan, _active, _inventory, settled = _plan(context)
    if not settled:
        return outcome_archive_firing.record(
            context.layout, reading, unsettled_report(started, context)
        )
    floor, report = _execute(_archive_run(context, plan))
    # The baseline is recorded before the report that describes it, so the
    # persisted report never claims a baseline write that failed afterwards.
    report = outcome_archive_firing.record(context.layout, reading, report)
    if floor is None:
        return report
    return install_state(context, floor, report)


def _plan(
    context: ArchiveContext,
) -> tuple[Plan, ActiveHistory, Inventory, bool]:
    """Read one consistent store version and plan one run from it.

    The inventory and the active file are read together, retrying a seal that
    lands between them. A plan built from a torn pair would count neither the
    sealed copy nor its active rows, and the same reading supplies a dry-run
    report, so both describe one version. The active file is measured against
    the cutoff so the plan's budgets count only the rows retention keeps, while
    its whole-file figures still describe what the writer holds. A run whose
    age bound is withheld measures the whole active file, because every row the
    writer holds is then retained history.

    Returns
    -------
    tuple[Plan, ActiveHistory, Inventory, bool]
        The operations to perform, what the active file held, the inventory
        they were read with, and whether the readings describe one version of
        the store. False means no snapshot settled within the bounded
        attempts, so the caller must report an unsettled result rather than
        act on the plan.
    """
    layout = context.layout
    cutoff = (
        None
        if context.clock_decision.suppress_age
        else context.policy.cutoff(context.now)
    )
    floor = outcome_segment_state.read_retention_floor(layout)
    inventory, active, settled = outcome_segment_inventory.settled_snapshot(
        layout, floor.sequence, cutoff=cutoff, on_retry=context.on_retry
    )
    return (
        plan_run(
            inventory,
            context.policy,
            PlanInputs(
                now=context.now,
                active=active,
                operation=context.operation,
                suppress_age=context.clock_decision.suppress_age,
            ),
        ),
        active,
        inventory,
        settled,
    )


def _archive_run(context: ArchiveContext, plan: Plan) -> outcome_archive_run.ArchiveRun:
    """Bind one plan to the context its execution shares.

    Returns
    -------
    ArchiveRun
        The immutable inputs of one execution pass.
    """
    return outcome_archive_run.ArchiveRun(
        context=context,
        plan=plan,
        summary=PlanSummary.of(plan),
        started_at=context.now,
    )


def _execute(
    run: outcome_archive_run.ArchiveRun,
) -> tuple[int | None, RunReport]:
    """Prepare the store, perform the plan and report what settled.

    Persisting the report is left to the locked caller: writing state is a
    separate effect from deciding what the run achieved.

    A state write that fails does not discard the report of work already done:
    the archive and its evictions are real even when ``retention.json`` could
    not be replaced. The run reports ``failed`` with ``state_write_failed``,
    so a timer retries and the next run rewrites the state from disk.

    The floor gets its own attempt before that failure is returned: a later
    run that deletes nothing learns about this run's deletions only from the
    recorded floor, so a transient failure must not turn them into permanent
    gaps. A retry that still cannot replace ``retention.json`` falls back to
    ``retention-pending.json``, which readers merge with the primary record;
    only when both refuse the write is the loss reported as a gap.

    Returns
    -------
    tuple[int | None, RunReport]
        The recorded floor, when measured, and the report.
    """
    _prepare_store(run.context)
    outcome = outcome_archive_run.RunOutcome()
    try:
        _perform(run, outcome)
        layout = run.context.layout
        floor = outcome_archive_state.retention_floor(
            outcome_segment_inventory.read_inventory(layout),
            outcome_segment_state.read_retention_floor(layout),
            outcome,
            outcome_segment_removed.removed_sequences(layout.archive_dir),
        )
        measured = _measure(run, floor)
        return floor, _build_report(run, outcome, measured)
    except UnknownActiveHistoryError:
        return unmeasured_after_work(run, outcome, "unreadable")
    except OSError as error:
        # A full filesystem stays retryable even though the work succeeded, so
        # the reason keeps the classification the earlier headroom check uses.
        return unmeasured_after_work(
            run, outcome, outcome_archive_evict.failure_reason(error)
        )


@dc.dataclass(frozen=True, slots=True)
class _Measured:
    """One settled store version read for the report.

    Attributes
    ----------
    inventory : Inventory
        The final inventory.
    active : ActiveHistory
        The final active-file history.
    settled : bool
        Whether the pair describes one version of the store.
    """

    inventory: Inventory
    active: ActiveHistory
    settled: bool


def _measure(run: outcome_archive_run.ArchiveRun, floor: int) -> _Measured:
    """Read one settled store version for the report.

    Returns
    -------
    _Measured
        The final readings and whether they describe one store version.
    """
    cutoff = (
        None
        if run.context.clock_decision.suppress_age
        else run.context.policy.cutoff(run.started_at)
    )
    inventory, active, settled = outcome_segment_inventory.settled_snapshot(
        run.context.layout,
        floor,
        cutoff=cutoff,
        on_retry=run.context.on_retry,
    )
    return _Measured(inventory=inventory, active=active, settled=settled)


def _build_report(
    run: outcome_archive_run.ArchiveRun,
    outcome: outcome_archive_run.RunOutcome,
    measured: _Measured,
) -> RunReport:
    """Build the report from one measured store version.

    The values are read by ``_measure``; this function only classifies them.

    Returns
    -------
    RunReport
        The completed run's report, before it is persisted.
    """
    if not measured.settled:
        # The writer kept sealing across every reading, so the report cannot
        # bind rows to one version of the store. Report it as retryable rather
        # than recording an undercount as success.
        outcome.retention_unsettled = True
    elif outcome_archive_settled.retention_owes_work(
        measured.inventory, measured.active, run
    ):
        # The writer can append or seal between the last retention pass and
        # this read. The report must not claim the store is within its bounds
        # when the next firing still has history to evict.
        outcome.retention_unsettled = True
    settled = SettledStore(
        inventory=measured.inventory,
        active=measured.active,
        retention_unsettled=outcome.retention_unsettled,
        is_settled=measured.settled,
    )
    return outcome_archive_settled.settled_report(run, outcome, settled)


def _prepare_store(context: ArchiveContext) -> None:
    """Create the state directory, remove abandoned work and prove headroom.

    The pass deletes every temporary this code abandoned in the archive
    directory, every maintenance temporary in the sealed directory, and the
    removal records a surviving sequence disproves. The writer's own metadata
    temporaries are never touched: they do not carry the maintenance prefix.
    A sealed directory that exists also needs room, because an in-place
    rewrite keeps its temporary beside the source it replaces.
    """
    layout = context.layout
    outcome_archive_fs.ensure_private_directory(layout.archive_dir)
    _remove_abandoned_maintenance(layout)
    outcome_archive_lock.require_headroom(
        layout.archive_dir, context.policy.headroom_bytes
    )
    if layout.sealed_dir.is_dir():
        outcome_archive_lock.require_same_device(layout.sealed_dir, layout.archive_dir)
        outcome_archive_lock.require_headroom(
            layout.sealed_dir, context.policy.headroom_bytes
        )


def _remove_abandoned_maintenance(layout: SegmentLayout) -> None:
    """Delete abandoned temporaries and disproved removal records.

    Only names maintenance itself wrote are removed: the archive directory's
    ``.tmp`` files, the sealed directory's ``.retain-*.tmp`` files, and a
    removal record whose sequence the store still holds.
    """
    outcome_archive_cleanup.remove_stale_temps(layout.archive_dir)
    outcome_archive_cleanup.remove_maintenance_files(
        layout.sealed_dir, outcome_segments.SEALED_TEMP_PREFIX
    )
    # The rename protocol cannot leave a record beside a sequence the store
    # still holds. A record that does coexist with one contradicts the store,
    # so the run reports it rather than trusting the record.
    outcome_segment_removed.reconcile_removals(layout)
    _remove_removal_leftovers(layout)


def _remove_removal_leftovers(layout: SegmentLayout) -> None:
    """Remove sealed files a partial removal left behind.

    ``remove_sealed_files`` unlinks the source, its metadata and its marker
    through one descriptor. A fault part-way leaves some of them, and a later
    unlink order cannot prevent that. A sequence with a removal record whose
    source and archive are both proven absent is therefore retried here, so
    the leftovers cannot outlive the removal they belong to.
    """
    for sequence in outcome_segment_removed.removed_sequences(layout.archive_dir):
        source = layout.sealed_dir / outcome_segments.segment_name(sequence)
        archive = layout.archive_dir / outcome_segments.archive_name(sequence)
        if is_proven_absent(source) and is_proven_absent(archive):
            remove_sealed_files(layout.sealed_dir, sequence)


def _perform(
    run: outcome_archive_run.ArchiveRun, outcome: outcome_archive_run.RunOutcome
) -> None:
    """Perform the plan and the retention passes it enables.

    Both phases run inside the caller's completed-work recovery: a retention
    pass re-plans from the store this run has just published, so a file it
    cannot read must record the deletions ``perform`` already made rather
    than escape as a report that omits them.
    """
    outcome_archive_run.perform(run, outcome)
    outcome.retention_unsettled = not outcome_archive_retain.retain(run, outcome)
