"""Observe the compiler barrier on both sides of actual scope placement."""

import contextlib
import time
import typing as typ
from pathlib import Path, PurePosixPath

import launch_helpers
from request_helpers import launch_pending
from systemd_harness import Harness, systemd_user_marks

from buildlimits import cgroups
from buildlimits.config import SupervisorConfig
from buildlimits.groups import Groups
from buildlimits.request_collector import scope_unit
from buildlimits.systemd import UserManager

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import selectors

    import pytest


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
    with _registry(selector) as (groups, root):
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


@contextlib.contextmanager
def _registry(selector: selectors.BaseSelector) -> cabc.Generator[tuple[Groups, str]]:
    """Construct an isolated user-scope owner for real placement and drain checks.

    Yields
    ------
    tuple[Groups, str]
        The group owner and its private compiler slice.
    """
    with contextlib.closing(Harness(1)) as host:
        manager = UserManager()
        manager.control_unit("start", host.compilers_slice)
        root = manager.show(host.compilers_slice, "ControlGroup")["ControlGroup"]
        settings = SupervisorConfig(
            cache_mode="direct", compilers_slice=host.compilers_slice
        )
        groups = Groups(settings, manager, selector, time.monotonic)
        groups.slice_dir = cgroups.directory(PurePosixPath(root))
        yield groups, root


def test_terminated_scope_is_reported_only_after_kernel_emptiness(
    selector: selectors.BaseSelector,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Connect the real population observation to the production drain report."""
    entry = launch_pending(("/bin/sleep", "60"), cacheable=False)
    entry.plan = launch_helpers.plan()
    with _registry(selector) as (groups, _root):
        running = groups.place(entry, "g1", cached=False)
        assert running is not None, entry.exec_error
        real_population = cgroups.is_populated
        observations: list[bool] = []

        def observe(scope: Path) -> bool:
            """Record the adapter's actual kernel observation without replacing it."""
            assert scope == running.scope_dir, "probe exactly the admitted scope"
            populated = real_population(scope)
            observations.append(populated)
            return populated

        monkeypatch.setattr(cgroups, "is_populated", observe)
        try:
            assert not groups.signal_due_and_observe_empty({"g1"}), (
                "a held live child cannot drain"
            )
            assert observations == [True], "kernel population blocks the first report"
            assert groups.release(running), "release the compiler before termination"
            groups.terminate("g1")
            deadline = time.monotonic() + 15.0
            drained: list[str] = []
            while time.monotonic() < deadline:
                drained = groups.signal_due_and_observe_empty({"g1"})
                if drained:
                    break
                assert observations[-1], "every deferred drain observed population"
                time.sleep(0.01)
            assert drained == ["g1"], "termination must eventually empty its scope"
            assert observations[-1] is False, "only verified emptiness authorizes drain"
            # systemd may already have removed the empty transient scope. The
            # adapter verifies removal with stat, or reads populated=0 if it remains.
            assert not real_population(running.scope_dir), "the scope remains empty"
            assert launch_helpers.wait_reaped(running.child, timeout=5.0) != 0, (
                "the compiler must have ended under real scope termination"
            )
            groups.remove("g1")
            assert not groups.signal_due_and_observe_empty({"g1"}), (
                "cleanup cannot report the group again"
            )
        finally:
            running.child.abandon()
