"""Acceptance scenarios for Trucker composition on a real systemd user manager.

ADR 014 makes Trucker an in-scope backend: the wrapper runs the compiler as
its own child inside the group's scope, and the background helpers it starts
inherit that scope. These scenarios are the end-to-end evidence for that
shape, including the two ways it degrades: a Trucker that cannot serve a build,
and a helper that outlives the wrapper that started it.
"""

from pathlib import Path, PurePosixPath

import pytest
from harness_config import BackendSettings, TruckerSettings
from pytest_bdd import given, parsers, scenarios, then, when
from systemd_harness import (
    Harness,
    HarnessOptions,
    kill_group,
    systemd_user_marks,
    wait_for,
)
from systemd_world import World as BaseWorld
from systemd_world import background_script, parent_script, scenario_world

from buildlimits import cgroups

# A cancelled group is escalated after the harness's grace, and the helper
# ignores polite termination so only the escalation can end it.
pytestmark = [
    *systemd_user_marks("needs a systemd user manager and busctl"),
    pytest.mark.timeout(180),
]

scenarios("features/trucker_on_systemd.feature")

#: What the adapter tells a build that Trucker could not serve.
NOTICE = b"trucker is unavailable"


class World(BaseWorld):
    """One scenario's supervisor, the builds it ran and what they recorded."""

    def __init__(self) -> None:
        """Create a world with nothing started."""
        super().__init__()
        self.stderr: bytes = b""

    def helper_cgroup(self) -> PurePosixPath | None:
        """Read the control group the helper recorded.

        Returns
        -------
        PurePosixPath | None
            The helper's unified control-group path.
        """
        text = f"{self.marker('helper')}.cgroup"
        return cgroups.parse_unified_path(self.marker(text).read_text())


world = scenario_world(World)


@given(
    parsers.re(
        r"a supervisor with (?P<slots>\d+) slots? composing builds with Trucker$"
    )
)
def _trucker_supervisor(world: World, slots: str) -> None:
    """Start a supervisor that composes builds with Trucker."""
    world.harness = Harness(
        int(slots), backend=BackendSettings(trucker=TruckerSettings(enabled=True))
    )
    world.h.start()


@given(
    parsers.re(
        r"a supervisor with (?P<slots>\d+) slots? composing builds with Trucker "
        r"and a five second grace$"
    )
)
def _trucker_supervisor_with_grace(world: World, slots: str) -> None:
    """Start a supervisor whose grace is long enough to observe retention."""
    world.harness = Harness(
        int(slots),
        backend=BackendSettings(trucker=TruckerSettings(enabled=True)),
        options=HarnessOptions(cancel_grace_seconds=5.0),
    )
    world.h.start()


@given(
    parsers.re(
        r"a supervisor with (?P<slots>\d+) slots? composing builds with Trucker "
        r"but no Trucker installed$"
    )
)
def _trucker_missing(world: World, slots: str) -> None:
    """Start a supervisor configured for a Trucker client that cannot run."""
    world.harness = Harness(
        int(slots),
        backend=BackendSettings(
            trucker=TruckerSettings(
                enabled=True, executable="/nonexistent/trucker", serving=False
            )
        ),
    )
    world.h.start()


def _record_cgroup(world: World) -> str:
    """Return a compiler script that records its own control group."""
    return f"cat /proc/self/cgroup > {world.marker('cgroup')}"


@when("a build runs through Trucker")
def _build(world: World) -> None:
    """Run a build that records its control group and its parent's command line."""
    world.run_ok(f"{parent_script(world)}; {_record_cgroup(world)}")
    parent = world.marker("parent").read_text()
    assert "fake_trucker.py" in parent, parent


def _unified(path: Path) -> PurePosixPath | None:
    """Read a unified control-group path from a file, or ``None``.

    Returns
    -------
    PurePosixPath | None
        The recorded path, or ``None`` while the file is missing or empty.
    """
    try:
        return cgroups.parse_unified_path(path.read_text(encoding="ascii"))
    except OSError:
        return None


def _await_cgroup(path: Path, what: str) -> None:
    """Wait until one process has written its control-group record."""
    assert wait_for(lambda: _unified(path) is not None), (
        f"the {what} never recorded its control group"
    )


@when("a Trucker build leaves a helper outliving the wrapper")
def _helper_build(world: World) -> None:
    """Run a build whose wrapper starts a helper that ignores ``SIGTERM``."""
    world.h.env["FAKE_TRUCKER_HELPER"] = str(world.marker("helper"))
    world.h.env["FAKE_TRUCKER_HELPER_SECONDS"] = "60"
    world.h.env["FAKE_TRUCKER_WRAPPER"] = str(world.marker("wrapper"))
    world.h.env["FAKE_TRUCKER_EXITED"] = str(world.marker("wrapper-exited"))
    world.run(_record_cgroup(world))
    world.read_pid("helper")
    world.read_pid("wrapper")
    # Both records are written after the identifiers, so the step must wait for
    # the cgroup files themselves before the later steps read them.
    _await_cgroup(world.marker("helper.cgroup"), "helper")
    _await_cgroup(world.marker("cgroup"), "compiler")
    exited = world.marker("wrapper-exited")
    assert wait_for(lambda: exited.exists() and bool(exited.read_text().strip())), (
        "the wrapper never recorded its own exit"
    )


@when("a Trucker build starting a background process is cancelled")
def _cancel(world: World) -> None:
    """Run a build with two descendants, then cancel it while they wait."""
    world.h.env["FAKE_TRUCKER_HELPER"] = str(world.marker("helper"))
    world.h.env["FAKE_TRUCKER_HELPER_SECONDS"] = "60"
    process = world.run(background_script(world))
    world.read_pid("leader")
    world.read_pid("background")
    world.read_pid("helper")
    _await_cgroup(world.marker("helper.cgroup"), "helper")
    kill_group(process)
    process.wait(timeout=30)


@when("a build runs while Trucker is unavailable")
def _fallback_build(world: World) -> None:
    """Run a build while a configured Trucker cannot serve it."""
    _stdout, world.stderr = world.capture(parent_script(world))


@then("the compiler ran inside the build's scope")
def _inside_scope(world: World) -> None:
    """Check the recorded control group is a supervisor scope in its slice."""
    path = cgroups.parse_unified_path(world.marker("cgroup").read_text())
    assert path is not None, "the compiler reported a unified control group"
    assert cgroups.is_scope_name(path.name), path
    assert path.parent.name == world.h.compilers_slice, path


@then("the compiler's parent is the Trucker client")
def _parent_is_trucker(world: World) -> None:
    """Check the compiler was started by the wrapper rather than the adapter."""
    parent = world.marker("parent").read_text()
    assert "fake_trucker.py" in parent, parent


@then("the helper runs in the build's scope")
def _helper_scope(world: World) -> None:
    """Check the helper recorded the same scope as the compiler."""
    helper = world.helper_cgroup()
    compiler = _unified(world.marker("cgroup"))
    assert helper is not None, "the helper reported a unified control group"
    assert helper == compiler, (
        f"the helper left the group's scope: helper {helper}, compiler {compiler}"
    )
    assert cgroups.is_scope_name(helper.name), helper


@then("the token stays held while the helper lives")
def _held(world: World) -> None:
    """Check the wrapper's exit did not return the token while work remained.

    The wrapper records its own exit, and the helper's scope is still
    populated, so the hold is read after the leader has gone rather than while
    the group is still running. Nothing here reads a process the test did not
    start; the scope is the evidence.
    """
    helper = world.helper_cgroup()
    assert helper is not None, "the helper reported its control group"
    assert cgroups.is_populated(cgroups.directory(helper)), (
        "the helper's scope must still hold the helper"
    )

    def draining_with_held() -> bool:
        """Read one document after the supervisor has processed the exit."""
        document = world.h.status()
        admission = document.get("admission")
        return (
            isinstance(admission, dict)
            and admission.get("draining") == 1
            and document.get("held") == 1
        )

    assert wait_for(draining_with_held), world.h.status()


@then("the helper is killed when the grace expires")
def _killed(world: World) -> None:
    """Check escalation ended a helper that ignored polite termination.

    The adapter receives its result only after the scope is verified empty, so
    its exit is the evidence that the helper is gone.
    """
    process = world.builds[-1]
    process.wait(timeout=30)
    helper = world.helper_cgroup()
    assert helper is not None, "the helper reported its control group"
    assert not cgroups.is_populated(cgroups.directory(helper)), (
        "the helper's scope is still populated after the build finished"
    )


@then("no process from that group survives")
def _gone(world: World) -> None:
    """Check the whole group scope has emptied after cancellation."""
    helper = world.helper_cgroup()
    assert helper is not None, "the helper reported its control group"
    directory = cgroups.directory(helper)
    assert wait_for(lambda: not cgroups.is_populated(directory), timeout=30), (
        "a process from the cancelled group still populates its scope"
    )


@then("the build was not started through the Trucker client")
def _no_client(world: World) -> None:
    """Check the compiler's parent is not the Trucker wrapper."""
    world.assert_parent_lacks("trucker")


@then("the build's standard error says Trucker is unavailable")
def _notice(world: World) -> None:
    """Check the adapter told the build that Trucker could not serve it."""
    assert NOTICE in world.stderr, world.stderr


@then("the build admits one direct fallback")
def _fallback_metric(world: World) -> None:
    """Check the supervisor metered the admission as an uncached fallback."""
    assert wait_for(lambda: bool(world.metrics("request_admitted")), timeout=20), (
        world.h.journal()
    )
    admissions = world.metrics("request_admitted")
    assert len(admissions) == 1, admissions
    assert admissions[0].get("BUILD_LIMITS_CACHE_PATH") == "direct_fallback", admissions
    assert admissions[0].get("BUILD_LIMITS_CACHE_BACKEND") == "trucker", admissions


@then("the slot is free again")
def _free(world: World) -> None:
    """Check that the token came back once the group's scope emptied."""
    world.assert_slot_free()
