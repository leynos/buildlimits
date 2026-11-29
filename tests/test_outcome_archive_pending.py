"""The work a follow-up retention pass must still perform.

A run performs several bounded passes, and each must not repeat an applied
trim, retry a failed step, or invert the oldest-first order. These tests pin
the bookkeeping that decides those three questions, including the difference
between an entry that is proven gone and one the process may no longer inspect.
"""

import typing as typ
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st
from outcome_archive_helpers import NOW, layout, policy

from buildlimits import outcome_archive_pending
from buildlimits.outcome_archive_context import ActionResult
from buildlimits.outcome_archive_plan import Plan
from buildlimits.outcome_archive_run import ArchiveRun, RunOutcome
from buildlimits.outcome_archive_summary import PlanSummary
from buildlimits.outcome_segment_inventory import SegmentEntry
from buildlimits.outcome_segments import segment_name

if typ.TYPE_CHECKING:
    from buildlimits.outcome_archive_trim import Trim


def _entry(root: Path, sequence: int) -> SegmentEntry:
    """Build one sealed entry whose path the test may or may not create.

    Returns
    -------
    SegmentEntry
        The entry.
    """
    return SegmentEntry(
        sequence=sequence,
        path=layout(root).sealed_dir / segment_name(sequence),
        state="sealed",
        physical_bytes=10,
        logical_bytes=10,
        record_count=1,
        has_metadata=True,
    )


def _run(root: Path, plan: Plan) -> ArchiveRun:
    """Bind one plan to the shared test context.

    Returns
    -------
    ArchiveRun
        The run the bookkeeping reads.
    """
    from buildlimits.outcome_archive_context import ArchiveContext

    context = ArchiveContext(
        layout=layout(root),
        policy=policy(1_000_000),
        preset=0,
        now=NOW,
        quarantine_token=lambda: "0123456789ab",
        clock=lambda: NOW,
    )
    return ArchiveRun(context=context, plan=plan, summary=PlanSummary(), started_at=NOW)


def _trim() -> Trim:
    """Return one inert trim for a planned rewrite.

    Returns
    -------
    Trim
        The prefix policy.
    """
    from buildlimits.outcome_archive_trim import Trim

    return Trim()


def test_a_completed_removal_is_not_an_eviction_barrier(tmp_path: Path) -> None:
    """A failure recorded beside a completed deletion does not block newer work.

    A deletion that removes the file and then fails its directory sync records
    both a failure and a ``deleted`` action. The older entry is gone, so the
    newer steps the plan ordered after it may run.
    """
    first = _entry(tmp_path, 1)
    second = _entry(tmp_path, 2)
    run = _run(
        tmp_path,
        Plan(
            trims=((first, _trim()), (second, _trim())),
            deletes=(first, second),
        ),
    )
    outcome = RunOutcome(
        actions=[ActionResult("deleted", 1)],
        failures=[(1, "unreadable")],
    )

    assert outcome_archive_pending.failed_eviction(run, outcome) is None, (
        "a sequence that was really removed is no barrier"
    )


def test_a_failure_without_its_deletion_still_blocks_newer_work(
    tmp_path: Path,
) -> None:
    """An entry that may still exist keeps the oldest-first barrier."""
    first = _entry(tmp_path, 1)
    second = _entry(tmp_path, 2)
    run = _run(
        tmp_path,
        Plan(deletes=(first, second), trims=((second, _trim()),)),
    )
    outcome = RunOutcome(failures=[(1, "unreadable")])

    assert outcome_archive_pending.failed_eviction(run, outcome) == 1, (
        "the older sequence the budget asked for still blocks newer steps"
    )


def _narrowed(
    root: Path,
    plan: Plan,
    proven_absent: frozenset[int] = frozenset(),
) -> Plan:
    """Narrow one plan with no completed or failed work behind it.

    Returns
    -------
    Plan
        The steps a fresh pass may perform.
    """
    run = _run(root, plan)
    return outcome_archive_pending.narrow(
        run.plan,
        outcome_archive_pending.Done(
            failed=set(),
            blocked=None,
            applied={},
            removed=set(),
            proven_absent=proven_absent,
        ),
    )


def test_an_unproven_absence_is_not_treated_as_absent(tmp_path: Path) -> None:
    """Only a proven absence drops a step; an unproven one keeps it.

    ``Path.exists`` reports ``False`` for every ``OSError``, so a directory the
    process may no longer inspect must not silently lose its planned deletion
    and let a newer one run first. The caller passes no absence here, exactly
    as it would when its own probe could not establish one.
    """
    entry = _entry(tmp_path, 1)
    # The path is left absent on purpose: a bare existence check would drop the
    # step, while "absence was not proven" must keep it.
    narrowed = _narrowed(tmp_path, Plan(deletes=(entry,)))

    assert narrowed.deletes == (entry,), "the step survives an unproven absence"


def test_a_proven_absent_entry_is_dropped(tmp_path: Path) -> None:
    """An entry that is confirmed gone has no step left to perform."""
    entry = _entry(tmp_path, 1)

    narrowed = _narrowed(tmp_path, Plan(deletes=(entry,)), frozenset({1}))

    assert narrowed.deletes == (), "a missing entry is not acted on again"
    assert not outcome_archive_pending.has_work(narrowed), "nothing remains"


_ROOT = Path("/store")


def _fixture(sequence: int) -> SegmentEntry:
    """Build one entry at a fixed store path, with no fixture needed.

    Returns
    -------
    SegmentEntry
        The entry the property's plan names.
    """
    return _entry(_ROOT, sequence)


_SEQUENCES = st.lists(
    st.integers(min_value=1, max_value=20), min_size=1, max_size=6, unique=True
)
_STEPS = st.sets(st.integers(min_value=1, max_value=20), max_size=5)
_BARRIER = st.one_of(st.none(), st.integers(min_value=1, max_value=20))
_DONE = st.tuples(_SEQUENCES, _STEPS, _STEPS, _STEPS, _BARRIER)


@settings(deadline=None)
@given(case=_DONE)
def test_narrow_keeps_only_the_steps_that_can_still_run(
    case: tuple[list[int], set[int], set[int], set[int], int | None],
) -> None:
    """No step survives a removed or proven-absent sequence, or its barrier.

    The barrier is derived from the failures the way the run derives it, so
    this pins that no step at or after the oldest failed eviction runs.
    """
    sequences, failed, removed, proven, blocked = case
    entries = [_fixture(sequence) for sequence in sequences]
    plan = Plan(
        deletes=tuple(entries),
        trims=tuple((entry, _trim()) for entry in entries),
    )
    derived = [sequence for sequence in sequences if sequence in failed - removed]
    barrier = min(derived) if derived else blocked
    done = outcome_archive_pending.Done(
        failed=failed,
        blocked=barrier,
        applied={},
        removed=removed,
        proven_absent=frozenset(proven),
    )

    narrowed = outcome_archive_pending.narrow(plan, done)

    for entry, _policy in narrowed.trims:
        assert entry.sequence not in removed, "a removed entry is not trimmed"
        assert entry.sequence not in proven, "a proven-absent entry is not trimmed"
        assert barrier is None or entry.sequence < barrier, "the barrier holds"
    for entry in narrowed.deletes:
        assert entry.sequence not in removed, "a removed entry is not deleted again"
        assert entry.sequence not in proven, "a proven-absent entry is not deleted"
        assert barrier is None or entry.sequence < barrier, "the barrier holds"


@settings(deadline=None)
@given(
    sequences=_SEQUENCES,
    failed=_STEPS,
    removed=_STEPS,
)
def test_the_barrier_is_the_oldest_planned_failure_that_survived(
    sequences: list[int],
    failed: set[int],
    removed: set[int],
) -> None:
    """A removal that completed despite its fault is not a barrier."""
    entries = [_fixture(sequence) for sequence in sequences]
    plan = Plan(deletes=tuple(entries), trims=())
    run = _run(_ROOT, plan)
    outcome = RunOutcome(
        failures=[(sequence, "unreadable") for sequence in failed],
        actions=[ActionResult("deleted", sequence) for sequence in removed],
    )

    barrier = outcome_archive_pending.failed_eviction(run, outcome)

    expected = [sequence for sequence in sequences if sequence in failed - removed]
    assert barrier == (min(expected) if expected else None), (
        "the barrier is the oldest failure that was not a completed removal"
    )
