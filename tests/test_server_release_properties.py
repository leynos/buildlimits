"""Properties of the capacity rule that releases server-drain groups."""

import dataclasses as dc
import itertools

from hypothesis import given
from hypothesis import strategies as st

from buildlimits.admission_state import Group, GroupState
from buildlimits.effects import Exit
from buildlimits.server_release import owner_count, releasable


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
