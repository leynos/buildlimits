"""Observe the compiler barrier on both sides of actual scope placement."""

import contextlib
import selectors
import time
from pathlib import Path, PurePosixPath

import launch_helpers
from request_helpers import launch_pending
from systemd_harness import Harness, systemd_user_marks

from buildlimits import cgroups
from buildlimits.config import SupervisorConfig
from buildlimits.groups import Groups
from buildlimits.request_collector import scope_unit
from buildlimits.systemd import UserManager

pytestmark = systemd_user_marks("needs a systemd user manager and busctl")


def test_first_execution_in_placed_scope(
    selector: selectors.BaseSelector, tmp_path: Path
) -> None:
    """The very first compiler operation must observe the exact assigned scope."""
    marker = tmp_path / "membership"
    # The shell builtin reads its own membership before creating any descendant.
    script = 'read -r line </proc/self/cgroup && echo "$line" >"$1"'
    entry = launch_pending(
        ("/bin/sh", "-c", script, "probe", str(marker)), cacheable=False
    )
    entry.plan = launch_helpers.plan()
    with contextlib.closing(Harness(1)) as host:
        manager = UserManager()
        manager.control_unit("start", host.compilers_slice)
        root = manager.show(host.compilers_slice, "ControlGroup")["ControlGroup"]
        settings = SupervisorConfig(
            cache_mode="direct", compilers_slice=host.compilers_slice
        )
        groups = Groups(settings, manager, selector, time.monotonic)
        groups.slice_dir = cgroups.directory(PurePosixPath(root))
        expected = PurePosixPath(root) / scope_unit("g1", groups.process_id)
        running = groups.place(entry, "g1", cached=False)
        assert running is not None, entry.exec_error
        child = running.child
        try:
            proc = Path("/proc") / str(child.pid)
            assert cgroups.own_path(proc / "cgroup") == expected, "held in exact scope"
            assert (proc / "exe").samefile("/proc/self/exe"), "no exec before release"
            assert not marker.exists(), "compiler has not started"
            assert groups.release(running), "barrier must open after placement"
            assert launch_helpers.wait_reaped(child) == 0, "compiler must succeed"
            assert cgroups.own_path(marker) == expected, "compiler started in scope"
        finally:
            child.abandon()
