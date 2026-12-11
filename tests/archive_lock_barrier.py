"""A real archive run held at its own lock, released by the test.

Proving that a second timer firing reports busy needs a first run that is
*known* to hold the archive lock for as long as the second command runs. A
compression-time window, or stopping the process after seeing its lock, leaves
a race on a loaded host: the run can finish between the observation and the
stop. This barrier removes the race. The ``tests/process_hooks`` start-up
hook, asked through two environment variables that only the first run gets,
wraps ``ArchiveLock.__enter__`` so the run announces the lock it has just taken
and then waits, still holding it, for a release file. Both signals are files,
so neither side polls a clock or a process table, and the run is the installed
command doing its real work.
"""

import contextlib
import dataclasses as dc
import subprocess
import time
import typing as typ

import pytest
from archive_cli_helpers import REPO_ROOT, SCRIPT, unflushed_environment
from fake_cache_processes import kill_and_reap

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

__all__ = ["HeldRun", "held_run"]

# Starting the interpreter and importing the package is real work that a busy
# host can delay; the bound only names a run that never reaches its lock.
_LOCK_WAIT_SECONDS = 60.0
_FINISH_WAIT_SECONDS = 180.0
_KILL_WAIT_SECONDS = 10


@dc.dataclass(frozen=True, slots=True)
class HeldRun:
    """A running archive command that holds the lock until it is released.

    Attributes
    ----------
    process : subprocess.Popen[bytes]
        The running command.
    release_file : Path
        Creating this file lets the run continue past its lock.
    output_path : Path
        Where the run's standard output is written.
    errors_path : Path
        Where the run's standard error is written.
    """

    process: subprocess.Popen[bytes]
    release_file: Path
    output_path: Path
    errors_path: Path

    def finish(self) -> int:
        """Release the run and wait for it to end.

        Returns
        -------
        int
            The run's exit status.
        """
        self.release_file.touch()
        return self.process.wait(timeout=_FINISH_WAIT_SECONDS)


def _await_marker(marker: Path, process: subprocess.Popen[bytes]) -> None:
    """Wait for the run to announce its lock, failing early if it exits."""
    deadline = time.monotonic() + _LOCK_WAIT_SECONDS
    while not marker.exists():
        if process.poll() is not None:
            pytest.fail("the first run exited before it took the archive lock")
        if time.monotonic() >= deadline:
            pytest.fail("the first run never took the archive lock")
        time.sleep(0.005)


@contextlib.contextmanager
def held_run(directory: Path, arguments: cabc.Sequence[str]) -> cabc.Generator[HeldRun]:
    """Start ``run`` and yield once it holds the archive lock.

    Parameters
    ----------
    directory : Path
        A scratch directory for the hook, its signals and the run's output.
    arguments : Sequence[str]
        The command-line arguments that follow ``run``.

    Yields
    ------
    HeldRun
        The run, paused at its lock until ``finish`` releases it.

    Examples
    --------
    ``with held_run(tmp_path, arguments) as first:`` runs a second command
    against the held lock, and ``first.finish()`` lets the first one complete.
    """
    held_file = directory / "lock.held"
    release_file = directory / "lock.release"
    output_path = directory / "first.out"
    errors_path = directory / "first.err"
    environment = {
        **unflushed_environment(),
        "BUILDLIMITS_TEST_LOCK_HELD": str(held_file),
        "BUILDLIMITS_TEST_LOCK_RELEASE": str(release_file),
    }
    # The output goes to files: a pipe would fill and block the run, and a file
    # stays readable after the process is reaped.
    with (
        output_path.open("w", encoding="utf-8") as output,
        errors_path.open("w", encoding="utf-8") as errors,
    ):
        # A context manager would wait for the child without a bound;
        # kill_and_reap does the same work with a deadline.
        process = subprocess.Popen(  # pylint: disable=consider-using-with
            [SCRIPT, "run", *arguments],
            cwd=REPO_ROOT,
            env=environment,
            stdout=output,
            stderr=errors,
        )
        try:
            _await_marker(held_file, process)
            yield HeldRun(process, release_file, output_path, errors_path)
        finally:
            kill_and_reap(process, timeout=_KILL_WAIT_SECONDS)
