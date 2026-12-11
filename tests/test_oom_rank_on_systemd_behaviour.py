"""Acceptance scenarios for OOM ranking on a real systemd user manager.

The supervisor raises each launch child's ``oom_score_adj`` while it waits at
its barrier. These scenarios read ``/proc/<pid>/oom_score_adj`` of the
compilers the kernel actually runs, so they fail if the score were written to
the wrong process, lost across ``exec``, or not inherited by a child.
"""

from pathlib import Path

import pytest
from harness_config import KacheSettings
from pytest_bdd import given, parsers, scenarios, then, when
from restart_world import main_pid
from systemd_harness import Harness, HarnessOptions, systemd_user_marks
from systemd_world import World as BaseWorld
from systemd_world import scenario_world

pytestmark = [
    *systemd_user_marks("needs a systemd user manager and busctl"),
    pytest.mark.timeout(180),
]

scenarios("features/oom_rank_on_systemd.feature")

# A build records the compiler's score and a child shell's score, so a score
# that did not survive ``fork`` shows as a mismatch rather than a pass.
_RECORD = (
    "cat /proc/$$/oom_score_adj > {own}; "
    "/bin/sh -c 'cat /proc/$$/oom_score_adj' > {child}"
)


class World(BaseWorld):
    """One scenario's supervisor and the score its supervisor started with."""

    def __init__(self) -> None:
        """Create a world with nothing started."""
        super().__init__()
        self.supervisor_before: int | None = None

    def score(self, name: str) -> int:
        """Read a score a build recorded.

        Parameters
        ----------
        name : str
            The marker the build wrote it to.

        Returns
        -------
        int
            The recorded ``oom_score_adj``.
        """
        return int(self.marker(name).read_text().strip())

    def supervisor_score(self) -> int:
        """Read the running supervisor's ``oom_score_adj``.

        Returns
        -------
        int
            The score of the supervisor unit's main process.
        """
        pid = main_pid(self.h)
        return int(
            Path(f"/proc/{pid}/oom_score_adj").read_text(encoding="ascii").strip()
        )

    def start(self, harness: Harness, *, server_down: bool = False) -> None:
        """Start a harness, optionally take its cache server down, and note scores."""
        self.harness = harness
        harness.start()
        if server_down:
            self.stop_cache_server()
        self.supervisor_before = self.supervisor_score()


world = scenario_world(World)


@given(parsers.re(r"a supervisor with (?P<slots>\d+) slots?$"))
def _supervisor(world: World, slots: str) -> None:
    """Start a supervisor that runs builds directly."""
    world.start(Harness(int(slots)))


@given(
    parsers.re(
        r"a supervisor with (?P<slots>\d+) slots? ranking compiles at (?P<score>\d+)$"
    )
)
def _configured(world: World, slots: str, score: str) -> None:
    """Start a supervisor configured with a compile score."""
    options = HarnessOptions(compiler_oom_score_adj=int(score))
    world.start(Harness(int(slots), options=options))


@given(
    parsers.re(r"a supervisor with (?P<slots>\d+) slots? composing builds with kache$")
)
def _kache(world: World, slots: str) -> None:
    """Start a supervisor that composes builds with kache."""
    world.start(Harness(int(slots), kache=KacheSettings(enabled=True)))


@given(
    parsers.re(
        r"a supervisor with (?P<slots>\d+) slots? composing builds with sccache "
        r"whose server is down$"
    )
)
def _sccache(world: World, slots: str) -> None:
    """Start a supervisor that composes builds with sccache, then stop its server."""
    world.start(Harness(int(slots), cached=True), server_down=True)


@when("a build records its own score and its child's score")
def _record(world: World) -> None:
    """Run a build that writes the scores it and its child run at."""
    world.run_ok(_RECORD.format(own=world.marker("own"), child=world.marker("child")))


@then(parsers.re(r"the compiler and its child both run at score (?P<score>\d+)$"))
def _ranked(world: World, score: str) -> None:
    """Check the compiler and its child both carry the expected score."""
    assert (world.score("own"), world.score("child")) == (int(score), int(score)), (
        "the compiler and the process it forked inherit the raised score"
    )


@then("the supervisor keeps the score it had")
def _supervisor_unchanged(world: World) -> None:
    """Check ranking the compiler left the control plane's score alone."""
    assert world.supervisor_score() == world.supervisor_before, (
        "only the compile is raised, never the supervisor"
    )
    assert world.supervisor_before is not None, "the supervisor score was read at start"
    assert world.supervisor_before < 800, "the supervisor ranks below a compile"
