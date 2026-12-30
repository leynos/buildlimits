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


def test_launch_guard_projects_only_current_held_scope_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Launch composition excludes a removed group from the next guard reading."""
    from pathlib import Path
    from unittest import mock

    from buildlimits import group_wiring, kache_guard
    from buildlimits.config import SupervisorConfig
    from buildlimits.group_scope import Running
    from buildlimits.supervisor import Supervisor

    supervisor = Supervisor(
        SupervisorConfig(cache_mode="kache", kache_socket=Path("/run/kache.sock"))
    )
    refresh = mock.Mock()
    monkeypatch.setattr(kache_guard, "refresh", refresh)
    workflow = mock.Mock(
        side_effect=lambda _ports, placement, _effect: placement.inputs.refresh_guard()
    )
    monkeypatch.setattr(group_wiring, "launch_group", workflow)
    first = Running("one", 1, Path("/slice/one.scope"), mock.Mock())
    second = Running("two", 2, Path("/slice/two.scope"), mock.Mock())
    supervisor.groups.running.update(one=first, two=second)
    supervisor.groups.slice_dir = Path("/slice")
    try:
        supervisor._launch(1, "one", cached=True)
        refresh.assert_called_once_with(
            enabled=True,
            guard=supervisor.groups.guard,
            slice_dir=Path("/slice"),
            admitted=[first.scope_dir, second.scope_dir],
        )
        del supervisor.groups.running["one"]
        supervisor._launch(2, "two", cached=True)
        assert refresh.call_args.kwargs["admitted"] == [second.scope_dir], (
            "the next launch projects the current registry without stale coverage"
        )
    finally:
        supervisor.selector.close()


def test_recovery_does_not_load_outcome_recording() -> None:
    """A cold recovery import needs no recorder construction or persistence."""
    import subprocess
    import sys

    code = """
import sys
from buildlimits import group_recovery
assert "buildlimits.supervisor_outcome_setup" not in sys.modules
assert "buildlimits.outcome_store" not in sys.modules
ending = group_recovery.GroupEnding("group", False, True)
assert ending.group_id == "group"
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
