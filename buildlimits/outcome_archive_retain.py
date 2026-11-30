"""Settling the history one maintenance run leaves behind.

The writer never takes the archive lock, so it can seal a source after the run
has planned and before the follow-up passes look again. Each pass re-reads the
store, performs the repair, archive, reconcile, heal and orphan work it
discovers, then applies the retention the settled inventory plans. A
retention-only run performs the same passes without an archive step, so what a
seal leaves behind is measured and trimmed rather than compressed. The passes
are bounded; a run that still finds work reports an unsettled result so the
next firing retries.
"""

import dataclasses as dc
import typing as typ

from buildlimits import outcome_archive_pending, outcome_segment_inventory
from buildlimits.outcome_archive_active import active_history
from buildlimits.outcome_archive_fs import is_proven_absent
from buildlimits.outcome_archive_plan import PlanInputs, PlanSummary, plan_run
from buildlimits.outcome_archive_run import (
    ArchiveRun,
    RunOutcome,
    perform,
    quarantined_history,
)

if typ.TYPE_CHECKING:
    from buildlimits.outcome_archive_pending import AppliedTrims
    from buildlimits.outcome_archive_plan import Plan

__all__ = ["retain"]

# Follow-up planning passes one run may make after its plan is performed. The
# first settles the sources this run archived, including a source the writer
# sealed mid-run, the second decides a count trim that had to wait for a time
# or byte trim to be applied, and the third applies a count trim the second
# pass discovered. Work a pass cannot finish is left for the next timer firing
# rather than retried without bound, and a check made after the last pass
# distinguishes "settled" from "ran out of passes".
#
# A pass also spends one iteration when the writer seals between the inventory
# scan and the active-file read: the plan would count neither copy, so it is
# abandoned and rebuilt from a fresh pair of reads.
_MAX_RETAIN_PASSES = 3


class _InventoryChangedError(Exception):
    """The writer sealed a source while a follow-up plan read the store.

    A seal moves rows out of the active file and into a source that a stale
    inventory does not list. Planning from that pair would count neither copy
    and could leave the store over its bound while reporting success, so the
    pass is abandoned and retried from a fresh pair of reads.
    """


def retain(run: ArchiveRun, outcome: RunOutcome) -> bool:
    """Apply retention to the store as it stands after the performed plan.

    The first plan saw the newly published archives as sealed sources, so it
    could not evict them. Re-planning over the settled store keeps the budgets
    true after one successful run instead of leaving the excess for the next
    timer firing. A run that only healed sidecars re-plans too, because the
    first plan had to fall back to each archive's physical size where a
    sidecar was missing or corrupt, which does not describe the logical bytes
    the archive holds.

    A source the writer seals during the run is discovered by the same pass
    and archived before the budget is planned over it, so a record cap can
    still be met in one firing. A trim is not repeated against the archive
    version it already rewrote, but the same trim against an archive the
    active file has since outgrown is a new decision and is applied. An
    archive, reconcile, heal or orphan step that failed is left for the next
    firing, and an eviction failure leaves that entry and every newer eviction
    to the next firing too, so the oldest-first order the budget planned is
    never inverted.

    Parameters
    ----------
    run : ArchiveRun
        The run whose performed plan and context the follow-up uses.
    outcome : RunOutcome
        The actions and failures accumulated so far.

    Returns
    -------
    bool
        Whether the bounded passes settled the store. False means work the run
        discovered is still pending, or a pass could not confirm what it saw,
        so the caller reports a retryable result rather than success.
    """
    progress = _Progress(
        applied=outcome_archive_pending.applied_trims(run, outcome),
        removed=outcome_archive_pending.removed(outcome),
    )
    return _run_passes(run, outcome, progress)


@dc.dataclass(frozen=True, slots=True)
class _Readings:
    """The store values one follow-up pass decides from.

    Attributes
    ----------
    plan : Plan
        The plan built from the reread store.
    proven_absent : frozenset[int]
        Sequences whose files the probe confirmed gone.
    retention_deferred : bool
        Whether the plan's trims and deletes wait for the store to settle.
    """

    plan: Plan
    proven_absent: frozenset[int]
    retention_deferred: bool


@dc.dataclass(slots=True)
class _Progress:
    """The work this run has already applied or removed.

    Attributes
    ----------
    applied : AppliedTrims
        The trims the performed plan applied, with their measurements.
    removed : set[int]
        Sequences this run removed whole.
    """

    applied: AppliedTrims
    removed: set[int]


def _run_passes(
    run: ArchiveRun,
    outcome: RunOutcome,
    progress: _Progress,
) -> bool:
    """Run the bounded follow-up passes.

    Returns
    -------
    bool
        Whether the passes settled the store.
    """
    for attempt in range(_MAX_RETAIN_PASSES):
        try:
            readings = _read_store(run)
        except _InventoryChangedError:
            # The store moved while this pass read it. Spend another bounded
            # pass on a fresh pair of reads rather than acting on a plan that
            # counted neither the sealed source nor its active rows.
            run.context.on_retry("retain", attempt + 1, "inventory_changed")
            continue
        pending = _narrowed(readings, run, outcome, progress)
        if pending is None:
            return True
        failures = len(outcome.failures)
        first_action = len(outcome.actions)
        perform(_follow_up_run(run, pending), outcome)
        if len(outcome.failures) > failures:
            # The failure is already reported, and it outranks a deferred
            # status: the next firing retries what this one could not change.
            return True
        if quarantined_history(outcome, first_action):
            # The pass returned before its eviction steps, so none of this
            # plan's trims or deletions ran. Crediting them would make the
            # next pass filter the still-present entries as already handled
            # and report the store settled with its budget unmet. The plan is
            # rebuilt from the store as the quarantine left it instead.
            continue
        progress.applied.update(outcome_archive_pending.measured(pending.trims))
        progress.removed.update(entry.sequence for entry in pending.deletes)
    try:
        # The last pass may have finished the last operation, so a check made
        # without mutating anything distinguishes a settled store from one
        # that merely ran out of passes.
        readings = _read_store(run)
    except _InventoryChangedError:
        return False
    return _narrowed(readings, run, outcome, progress) is None


def _read_store(run: ArchiveRun) -> _Readings:
    """Read the store and probe the entries one follow-up pass decides from.

    Returns
    -------
    _Readings
        The values the narrowing step consumes.

    Notes
    -----
    `_InventoryChangedError` propagates from ``_replan`` when a seal changed
    the inventory across the active-file read.
    """
    follow_up = _replan(run)
    return _Readings(
        plan=follow_up,
        proven_absent=_proven_absent(follow_up),
        retention_deferred=follow_up.retention_deferred,
    )


def _narrowed(
    readings: _Readings,
    run: ArchiveRun,
    outcome: RunOutcome,
    progress: _Progress,
) -> Plan | None:
    """Narrow the read plan to work this run has not done.

    Returns
    -------
    Plan or None
        None when the store plans no further work.
    """
    narrowed = outcome_archive_pending.narrow(
        readings.plan,
        outcome_archive_pending.Done(
            failed={sequence for sequence, _reason in outcome.failures},
            blocked=outcome_archive_pending.failed_eviction(run, outcome),
            applied=progress.applied,
            removed=progress.removed,
            proven_absent=readings.proven_absent,
        ),
    )
    if outcome_archive_pending.has_work(narrowed):
        return narrowed
    # A deferred budget with nothing left to perform cannot settle in this
    # run: no action repairs it. Returning the empty plan keeps the run
    # retryable instead of claiming success over a budget it could not
    # measure, while a store with nothing pending reports settled.
    return narrowed if readings.retention_deferred else None


def _proven_absent(plan: Plan) -> frozenset[int]:
    """Probe the plan's entries for a confirmed absence.

    The bookkeeping module decides which steps to keep; only the caller that
    owns the store probes its files. A lookup that fails for any reason other
    than absence leaves the step in place, so its failure is recorded.

    Returns
    -------
    frozenset[int]
        Sequences whose files are confirmed gone.
    """
    entries = [
        *plan.sealed_repairs,
        *(entry for entry, _trim in plan.trims),
        *plan.deletes,
    ]
    return frozenset(
        entry.sequence for entry in entries if is_proven_absent(entry.path)
    )


def _replan(run: ArchiveRun) -> Plan:
    """Plan the store as it stands now, including any concurrent seal.

    The writer never takes the archive lock, so it can seal between the
    inventory scan and the active-file read. Such a seal moves rows out of the
    active file and into a source the first scan does not list, so the pair
    would count neither copy. Reading the inventory again after the active
    file detects that move; a seal after the second read is harmless, because
    the plan then describes the store as it stood when the active file was
    read.

    Returns
    -------
    Plan
        The operations the current inventory and active file call for.

    Raises
    ------
    _InventoryChangedError
        If a seal changed the inventory across the active-file read.
    """
    layout = run.context.layout
    inventory = outcome_segment_inventory.read_inventory(layout)
    # A firing whose age bound is withheld counts every committed active row,
    # exactly as its initial plan and final report do. Applying the cutoff here
    # would make a capacity bound plan against a smaller active total and leave
    # the store over its byte or record bound.
    cutoff = (
        None
        if run.context.clock_decision.suppress_age
        else run.context.policy.cutoff(run.context.now)
    )
    active = active_history(
        layout.active,
        cutoff=cutoff,
        on_retry=run.context.on_retry,
    )
    if outcome_segment_inventory.read_inventory(layout) != inventory:
        msg = "a source was sealed while the follow-up plan read the store"
        raise _InventoryChangedError(msg)
    return plan_run(
        inventory,
        run.context.policy,
        PlanInputs(
            now=run.context.now,
            active=active,
            operation=run.context.operation,
            suppress_age=run.context.clock_decision.suppress_age,
        ),
    )


def _follow_up_run(run: ArchiveRun, plan: Plan) -> ArchiveRun:
    """Bind one follow-up plan to the context of the performed run.

    Returns
    -------
    ArchiveRun
        The follow-up plan as an executable run.
    """
    return ArchiveRun(
        context=run.context,
        plan=plan,
        summary=PlanSummary.of(plan),
        started_at=run.started_at,
    )
