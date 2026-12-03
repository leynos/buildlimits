"""Properties of the retention floor's contiguous walk.

The floor may advance only across sequences a run deleted without leaving a
hole. A deletion beyond the first hole must not excuse that hole, because a
sequence the run did not delete may have been lost rather than removed.
"""

from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from buildlimits.outcome_archive_context import ActionResult
from buildlimits.outcome_archive_run import RunOutcome
from buildlimits.outcome_archive_state import contiguous_floor, retention_floor
from buildlimits.outcome_segment_inventory import Inventory, SegmentEntry
from buildlimits.outcome_segment_state import RetentionFloor

_START = st.integers(min_value=0, max_value=10_000)
_OFFSET = st.integers(min_value=-5, max_value=80)
_SETTINGS = settings(deadline=None)


@_SETTINGS
@given(start=_START, offsets=st.lists(_OFFSET, max_size=50))
def test_the_floor_stops_at_the_first_sequence_not_deleted(
    start: int, offsets: list[int]
) -> None:
    """The floor is the first sequence at or above the start not removed."""
    deleted = {start + offset for offset in offsets}

    floor = contiguous_floor(start, deleted)

    assert floor >= start, "the floor never moves below its start"
    assert floor not in deleted, "the floor names a sequence the run did not delete"
    assert all(sequence in deleted for sequence in range(start, floor)), (
        "every sequence the floor passes was deleted by the run"
    )


@_SETTINGS
@given(
    start=_START,
    offsets=st.lists(_OFFSET, max_size=50),
    extra=st.integers(min_value=0, max_value=200),
)
def test_a_deletion_beyond_the_first_hole_does_not_advance_the_floor(
    start: int, offsets: list[int], extra: int
) -> None:
    """A deletion past the first hole cannot excuse a sequence below it."""
    deleted = {start + offset for offset in offsets}
    floor = contiguous_floor(start, deleted)
    beyond = floor + extra + 1

    assert contiguous_floor(start, deleted | {beyond}) == floor, (
        "a deletion beyond the first hole leaves the floor where it stopped"
    )


def _inventory(sequences: set[int]) -> Inventory:
    """Build one inventory holding the supplied sealed sequences.

    Returns
    -------
    Inventory
        The inventory the floor derivation reads.
    """
    return Inventory(
        sealed=tuple(
            SegmentEntry(
                sequence=sequence,
                path=Path(f"/sealed/{sequence}.jsonl"),
                state="sealed",
                physical_bytes=1,
                logical_bytes=1,
                record_count=1,
                has_metadata=True,
            )
            for sequence in sorted(sequences)
        )
    )


_SEQUENCES = st.sets(st.integers(min_value=1, max_value=40), max_size=12)


@_SETTINGS
@given(
    present=_SEQUENCES,
    deleted=_SEQUENCES,
    durable=_SEQUENCES,
    previous=st.one_of(st.none(), st.integers(min_value=1, max_value=40)),
)
def test_a_durable_removal_advances_the_floor_only_for_an_absent_sequence(
    present: set[int],
    deleted: set[int],
    durable: set[int],
    previous: int | None,
) -> None:
    """A marker for a held sequence cannot advance the floor."""
    inventory = _inventory(present)
    state = RetentionFloor(
        sequence=previous, state="recorded" if previous is not None else "missing"
    )
    outcome = RunOutcome(
        actions=[ActionResult("deleted", sequence) for sequence in deleted]
    )

    floor = retention_floor(inventory, state, outcome, durable)
    without_held = retention_floor(inventory, state, outcome, durable - present)

    assert floor == without_held, (
        "a durable removal the store still holds cannot change the floor"
    )
    if previous is not None:
        assert floor >= previous, "a recorded floor never falls"
        assert all(
            sequence in deleted | (durable - present)
            for sequence in range(previous, floor)
        ), "the floor passes only sequences counted as deleted"


@_SETTINGS
@given(present=_SEQUENCES, durable=_SEQUENCES, previous=st.integers(1, 40))
def test_a_durable_removal_equals_an_action_deletion(
    present: set[int], durable: set[int], previous: int
) -> None:
    """The persisted removal and a performed one advance the floor alike."""
    inventory = _inventory(present)
    state = RetentionFloor(sequence=previous, state="recorded")
    absent = durable - present
    actions = RunOutcome(
        actions=[ActionResult("deleted", sequence) for sequence in absent]
    )

    recorded = retention_floor(inventory, state, RunOutcome(), durable)
    performed = retention_floor(inventory, state, actions, set())

    assert recorded == performed, "an absent durable removal is a deletion"
