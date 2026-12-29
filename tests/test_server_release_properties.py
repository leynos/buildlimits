"""Properties of the capacity and settle rules that release server-drain groups.

It compares server_release capacity and settlement outputs with generated
histories, guarding ordering and retained ownership invariants.
"""

import dataclasses as dc
import itertools
import typing as typ

from hypothesis import given
from hypothesis import strategies as st

from buildlimits import server_release
from buildlimits.admission_state import Group, GroupState
from buildlimits.effects import Exit
from buildlimits.server_release import owner_count, releasable, settled

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@dc.dataclass(frozen=True, slots=True)
class LedgerSpec:
    """The group counts one generated admission ledger holds."""

    owners: int
    clean: int
    orphan: int
    draining: int
    uncached: int


LEDGERS = st.builds(
    LedgerSpec,
    owners=st.integers(min_value=0, max_value=6),
    clean=st.integers(min_value=0, max_value=4),
    orphan=st.integers(min_value=0, max_value=4),
    draining=st.integers(min_value=0, max_value=6),
    uncached=st.integers(min_value=0, max_value=3),
)


def _groups(spec: LedgerSpec) -> tuple[list[Group], list[Group]]:
    """Build a ledger with the requested owner and drained groups.

    Returns
    -------
    tuple[list[Group], list[Group]]
        Every group, and the server-drain groups in admission order.
    """
    identifiers = itertools.count(1)

    def group(cached: bool, state: GroupState, exit_: Exit | None = None) -> Group:
        """Build one group with a unique identifier and token."""
        index = next(identifiers)
        return Group(f"g{index}", index, bytes([index]), cached, state, exit=exit_)

    running = [group(True, GroupState.RUNNING) for _ in range(spec.owners)]
    clean_draining = [
        group(True, GroupState.DRAINING, Exit(code=0)) for _ in range(spec.clean)
    ]
    orphan_draining = [
        group(True, GroupState.DRAINING, Exit(signal=9)) for _ in range(spec.orphan)
    ]
    drained = [
        group(True, GroupState.SERVER_DRAIN, Exit(signal=9))
        for _ in range(spec.draining)
    ]
    uncached_running = [group(False, GroupState.RUNNING) for _ in range(spec.uncached)]
    return running + clean_draining + orphan_draining + drained + uncached_running, (
        drained
    )


@given(spec=LEDGERS, active=st.integers(min_value=0, max_value=12))
def test_the_release_rule_attributes_by_capacity(spec: LedgerSpec, active: int) -> None:
    """The rule releases a capacity surplus, oldest first, and never more."""
    groups, drained = _groups(spec)
    released = releasable(groups, active)
    expected_owners = spec.owners + spec.orphan
    expected = max(0, len(drained) - max(0, active - expected_owners))

    assert owner_count(groups) == expected_owners, (
        "only running and orphan-capable cached groups own work"
    )
    assert len(released) == expected, "the capacity formula fixes the release count"
    assert released == drained[: len(released)], "release is oldest first"
    assert len(releasable(groups, active + 1)) <= len(released), (
        "more visible work never releases more tokens"
    )
    if active <= expected_owners + len(drained):
        remaining = expected_owners + len(drained) - len(released)
        assert remaining >= active, "the remaining tokens still cover the work"


# One reading: seconds since the previous one, and how many of the oldest
# still-held groups the capacity rule selects.
READINGS = st.lists(
    st.tuples(
        st.floats(min_value=0.0, max_value=3.0, allow_nan=False),
        st.integers(min_value=0, max_value=4),
    ),
    min_size=1,
    max_size=40,
)


def _run_length(history: list[tuple[float, set[str]]], group_id: str) -> float:
    """Measure how long the latest reading's unbroken run has selected a group.

    Returns
    -------
    float
        Seconds from the first reading of the run to the latest reading.
    """
    now = history[-1][0]
    began = now
    for instant, selected in reversed(history):
        if group_id not in selected:
            break
        began = instant
    return now - began


@given(
    groups=st.integers(min_value=1, max_value=4),
    settle=st.floats(min_value=0.5, max_value=8.0, allow_nan=False),
    readings=READINGS,
)
def test_a_release_needs_a_surplus_that_held_for_the_settle_period(
    groups: int, settle: float, readings: list[tuple[float, int]]
) -> None:
    """A group returns exactly when every reading for ``settle`` seconds chose it.

    The oracle rescans the whole reading history rather than trusting the
    rule's own bookkeeping, so a release on one low sample, a run that a gap
    should have broken, or a token held after its surplus settled all fail.
    """
    held = _groups(LedgerSpec(0, 0, 0, groups, 0))[1]
    since: cabc.Mapping[str, float] = {}
    history: list[tuple[float, set[str]]] = []
    now = 0.0
    for gap, count in readings:
        now += gap
        selected = held[:count]
        history.append((now, {group.group_id for group in selected}))
        settlement = settled(selected, since, now=now, settle=settle)

        mature = [_run_length(history, group.group_id) >= settle for group in selected]
        expected = list(itertools.takewhile(bool, mature))
        assert list(settlement.releases) == selected[: len(expected)], (
            "exactly the oldest groups whose surplus held for the period return"
        )
        held = [group for group in held if group not in settlement.releases]
        since = settlement.since


@given(readings=READINGS)
def test_a_reading_alone_never_returns_a_token(
    readings: list[tuple[float, int]],
) -> None:
    """With the production period, a release always follows an earlier reading."""
    assert server_release.RELEASE_SETTLE_SECONDS > 0, "the default settles"
    held = _groups(LedgerSpec(0, 0, 0, 4, 0))[1]
    since: cabc.Mapping[str, float] = {}
    now = 0.0
    previous: set[str] = set()
    for gap, count in readings:
        now += gap
        selected = held[:count]
        settlement = settled(selected, since, now=now)
        released = {group.group_id for group in settlement.releases}
        assert released <= previous, "a release follows an earlier selection"
        previous = {group.group_id for group in selected}
        held = [group for group in held if group.group_id not in released]
        since = settlement.since


@given(spec=LEDGERS, verified=st.booleans())
def test_first_sample_requires_an_explicit_empty_proof(
    spec: LedgerSpec, *, verified: bool
) -> None:
    """Only a verified-empty proof can release an eligible group on its first sample."""
    _ledger, selected = _groups(spec)
    proof = server_release.release_proof(verified_empty=verified)
    result = server_release.settled_from_proof(selected, {}, now=10.0, proof=proof)
    if verified:
        assert result.releases == tuple(selected), (
            "empty proof releases the eligible set in order"
        )
        assert not result.since, "the proof leaves no interval waiting"
    else:
        assert not result.releases, "a first live sample cannot mature a selection"
        assert set(result.since) == {group.group_id for group in selected}, (
            "the live sample starts every eligible interval"
        )
