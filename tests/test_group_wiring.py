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


def test_cleanup_yields_before_advancing_to_another_group() -> None:
    """An outcome failure cannot start cleanup of the following group."""
    from unittest import mock

    from buildlimits import group_recovery
    from buildlimits.admission_state import Group
    from buildlimits.group_control import DrainControl

    control = mock.create_autospec(DrainControl, instance=True, spec_set=True)
    control.signal_due_and_observe_empty.return_value = ["one", "two"]
    group = Group("one", 1, b"a", cached=False)
    apply = mock.Mock()
    emptied = mock.Mock(return_value=[])
    ports = group_recovery.EmptyPorts(lambda _: group, emptied, apply, lambda *_: None)
    endings = group_recovery.empty_groups({"one", "two"}, control, ports)
    control.remove.assert_not_called()
    ending = next(endings)
    assert ending.group_id == "one", (
        "the first completed group is yielded before the second is removed"
    )
    control.remove.assert_called_once_with("one")
    emptied.assert_called_once_with("one")
    apply.assert_called_once_with([])
    # Recording runs at the caller between yields. A caller that stops here models
    # a failed recorder and must leave the next group's ownership untouched.
    control.remove.assert_called_once_with("one")
