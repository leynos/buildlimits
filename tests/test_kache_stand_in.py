"""The kache stand-in's failure paths: stalls, exits, and cleanup.

:mod:`test_kache_guard` uses the stand-in for its positive reading. These tests
cover what the stand-in itself does when the child is not the running process
the guard needs: it must fail within the deadline, name the child's state, and
leave nothing behind. The descriptor guard brackets each test, so a child left
running or a pipe left open fails it at teardown.
"""

import subprocess
import time
from pathlib import Path

import pytest
from kache_stand_in import (
    READY_LINE,
    assert_stand_in_is_running,
    await_ready,
    start_ready_kache,
)


def test_a_stand_in_that_stalls_mid_line_fails_within_the_deadline() -> None:
    """A partial echo must fail the handshake, not hang the test.

    ``select`` says only that some output is readable. A child that writes part
    of the readiness line and then holds its stdout open would block a plain
    ``readline`` for ever, so the test would never reach its ``finally``. The
    exchange is accumulated under one deadline instead, and the failure names
    what was received so a stall is not mistaken for a guard defect.
    """
    script = 'printf "half a line"; while :; do read -r _ || sleep 0.05; done'
    # The handle is closed in the ``finally`` below, after the child is reaped.
    process = subprocess.Popen(  # pylint: disable=consider-using-with
        ["/bin/bash", "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )
    try:
        started = time.monotonic()
        with pytest.raises(AssertionError, match="half a line"):
            await_ready(process, READY_LINE, 0.5)
        elapsed = time.monotonic() - started
        assert elapsed < 5.0, "the stalled echo failed within the deadline"
    finally:
        process.kill()
        process.wait(timeout=10)
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                stream.close()


def test_a_stand_in_that_exits_is_named_in_the_failure() -> None:
    """A child that has gone fails before the guard read, with its status named.

    The guard's positive assertion would also fail, but it would read as the
    guard missing something. Naming the exit status and the executable link
    says the stand-in itself was no longer there.
    """
    # The child is reaped by the ``wait`` below, so no handle outlives it.
    process = subprocess.Popen(  # pylint: disable=consider-using-with
        ["/bin/true"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    process.wait(timeout=10)
    with pytest.raises(AssertionError, match="exited before the guard read it"):
        assert_stand_in_is_running(process)


def test_a_stand_in_that_exits_at_once_is_killed_and_reaped(tmp_path: Path) -> None:
    """A child that never becomes ready is reaped, and its pipes are closed.

    The descriptor guard brackets this test, so a child left running or a pipe
    left open would fail it at teardown; this asserts the failure a caller sees
    first, and names the child's exit status.
    """
    with pytest.raises(AssertionError, match="returncode"):
        start_ready_kache(tmp_path, source="/bin/true")
