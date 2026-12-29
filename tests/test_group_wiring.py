"""Check compiler composition's stop observation independently of supervisor state."""

import pytest

from buildlimits.group_wiring import stop_mode


@pytest.mark.parametrize(
    ("immediate", "graceful", "expected"),
    [
        (False, False, "none"),
        (False, True, "graceful"),
        (True, False, "immediate"),
        (True, True, "immediate"),
    ],
)
def test_stop_mode_reads_explicit_flags(
    *, immediate: bool, graceful: bool, expected: str
) -> None:
    """The strongest requested stop mode wins using only the supplied observations."""
    assert stop_mode(lambda: immediate, lambda: graceful) == expected, (
        "an immediate stop takes priority over a graceful request"
    )


def test_draining_selection_excludes_running_and_server_work() -> None:
    """Only a leader-finished compiler needs a scope emptiness observation."""
    from buildlimits.admission_state import Group, GroupState
    from buildlimits.group_wiring import draining_groups

    groups = {
        state.value: Group(state.value, 1, b"a", cached=False, state=state)
        for state in GroupState
    }
    assert draining_groups(groups) == {GroupState.DRAINING.value}, (
        "running and detached-server work cannot retire through scope emptiness"
    )
