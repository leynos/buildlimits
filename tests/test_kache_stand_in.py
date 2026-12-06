"""The kache stand-in's failure paths: stalls, exits, chunking and cleanup.

:mod:`test_kache_guard` uses the stand-in for its positive reading. These tests
cover what the stand-in itself does when the child is not the running process
the guard needs: it must fail within the deadline, name the child's state, and
leave nothing behind. The descriptor guard brackets each test, so a child left
running or a pipe left open fails it at teardown.

The property tests drive the readiness exchange with a real pipe whose writes
are split at generated boundaries. The invariant is that the exchange succeeds
when the chunks concatenate to the readiness line and fails, naming the bytes
received, when the stream closes early — whatever the split.
"""

import collections.abc as cabc
import os
import subprocess
import threading
import time
import typing as typ
from pathlib import Path

import kache_stand_in
import pytest
from fake_cache_processes import kill_and_reap
from hypothesis import given, settings
from hypothesis import strategies as st
from kache_stand_in import (
    READY_LINE,
    StandInOptions,
    assert_stand_in_is_running,
    await_ready,
    start_ready_kache,
)


class _Sink:
    """Stand in for a child's standard input, which the exchange only writes."""

    def write(self, data: bytes) -> int:
        """Accept the readiness line.

        Parameters
        ----------
        data : bytes
            The bytes the exchange wrote.

        Returns
        -------
        int
            The number of bytes accepted.
        """
        return len(data)


class _StreamedProcess:
    """Stand in for a child whose stdout is a pipe the test writes.

    Only the attributes the readiness exchange and its failure message read are
    provided: the streams, the identifier and a poll result. The real child is
    the test process itself, so a failure message reads a real ``/proc`` link.
    """

    pid = os.getpid()

    def __init__(self, stdout: typ.IO[bytes], *, returncode: int | None = None) -> None:
        """Keep the pipe the exchange reads and the poll result it reports.

        Parameters
        ----------
        stdout : IO[bytes]
            The read end of the pipe the test writes the echo into.
        returncode : int or None
            What ``poll`` answers; ``None`` means a running child.
        """
        self.stdout = stdout
        self.stdin = _Sink()
        self._returncode = returncode
        self.poll_calls = 0

    def poll(self) -> int | None:
        """Report the child's exit status, or ``None`` while it runs.

        Each call is counted, so a test can assert that a failure consulted
        the child's state instead of only the bytes it received.

        Returns
        -------
        int or None
            The configured status.
        """
        self.poll_calls += 1
        return self._returncode


def _chunks(line: bytes, sizes: cabc.Iterable[int]) -> list[bytes]:
    """Split *line* at the given sizes, keeping every byte once.

    Parameters
    ----------
    line : bytes
        The line to split.
    sizes : Iterable[int]
        Requested chunk sizes; a size past the end takes what is left.

    Returns
    -------
    list[bytes]
        Chunks whose concatenation is *line*.
    """
    pieces: list[bytes] = []
    offset = 0
    for size in sizes:
        if offset >= len(line):
            break
        pieces.append(line[offset : offset + size])
        offset += size
    if offset < len(line):
        pieces.append(line[offset:])
    return pieces


@settings(deadline=None, max_examples=50)
@given(st.lists(st.integers(min_value=1, max_value=6), min_size=1, max_size=8))
def test_await_ready_accepts_any_split_of_the_echo(sizes: list[int]) -> None:
    """The exchange succeeds however the echo is split into chunks.

    A pipe is a byte stream, so the kernel may deliver the readiness line in
    any number of reads. The caller promises only that the bytes concatenate
    to the line, whatever the boundaries were.
    """
    read_fd, write_fd = os.pipe()
    stdout = os.fdopen(read_fd, "rb", buffering=0)
    chunks = _chunks(READY_LINE, sizes)

    def write_chunks() -> None:
        """Write the generated chunks, pausing so reads can see boundaries."""
        with os.fdopen(write_fd, "wb", buffering=0) as sink:
            for chunk in chunks:
                sink.write(chunk)
                time.sleep(0.001)

    writer = threading.Thread(target=write_chunks)
    writer.start()
    try:
        await_ready(
            typ.cast("subprocess.Popen[bytes]", _StreamedProcess(stdout)),
            READY_LINE,
            5.0,
        )
    finally:
        writer.join(timeout=5)
        stdout.close()
    assert not writer.is_alive(), "the writer finished before the exchange returned"


@settings(deadline=None, max_examples=50)
@given(st.integers(min_value=0, max_value=len(READY_LINE) - 1))
def test_await_ready_names_the_partial_echo_when_the_stream_closes(cut: int) -> None:
    """A stream that closes early fails, naming exactly the bytes received.

    The cut is where the child stopped writing; the failure must carry the
    prefix that did arrive, so a short echo is not mistaken for a guard defect.
    """
    read_fd, write_fd = os.pipe()
    stdout = os.fdopen(read_fd, "rb", buffering=0)
    partial = READY_LINE[:cut]
    os.write(write_fd, partial)
    os.close(write_fd)
    child = _StreamedProcess(stdout, returncode=1)
    try:
        with pytest.raises(AssertionError) as failure:
            await_ready(
                typ.cast("subprocess.Popen[bytes]", child),
                READY_LINE,
                5.0,
            )
    finally:
        stdout.close()
    assert repr(partial) in str(failure.value), "the failure names the bytes received"
    assert child.poll_calls == 1, "the failure consulted the child's state"


def _assert_failed_exchange_reaps(
    process: subprocess.Popen[bytes], *, timeout: float, match: str
) -> None:
    """Require a failing exchange to kill, reap and close its child.

    Parameters
    ----------
    process : subprocess.Popen
        The child the exchange is driven against.
    timeout : float
        The exchange deadline, in seconds.
    match : str
        A regular expression the failure message must carry.

    The assertions state what a failed exchange owes its caller: the child is
    reaped and both of its pipes are closed.
    """
    try:
        with pytest.raises(AssertionError, match=match):
            await_ready(process, READY_LINE, timeout, pid=process.pid)
        assert process.returncode is not None, "the failed handshake reaped the child"
        assert process.stdin is not None and process.stdin.closed, "stdin closed"
        assert process.stdout is not None and process.stdout.closed, "stdout closed"
    finally:
        kill_and_reap(process, timeout=10)


def test_a_stand_in_that_stalls_mid_line_fails_within_the_deadline() -> None:
    """A partial echo must fail the handshake, not hang the test.

    ``select`` says only that some output is readable. A child that writes part
    of the readiness line and then holds its stdout open would block a plain
    ``readline`` for ever, so the test would never reach its ``finally``. The
    exchange is accumulated under one deadline instead, and the failure names
    what was received so a stall is not mistaken for a guard defect.
    """
    script = 'printf "half a line"; while :; do read -r _ || sleep 0.05; done'
    # The handle is closed by the failed handshake, which kills and reaps it.
    process = subprocess.Popen(  # pylint: disable=consider-using-with
        ["/bin/bash", "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )
    started = time.monotonic()
    _assert_failed_exchange_reaps(process, timeout=0.5, match="half a line")
    assert time.monotonic() - started < 5.0, "the stall failed within the deadline"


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


def test_a_stand_in_that_exits_at_once_is_killed_and_reaped() -> None:
    """A child that never becomes ready is reaped, and its pipes are closed.

    The failed handshake owns the cleanup: it kills the child, waits for it,
    and closes the descriptors ``Popen`` created. The descriptor guard would
    catch a leak at teardown, but the reaping assertions state what the
    handshake promises.
    """
    # The handle is closed by the failed handshake, which kills and reaps it.
    process = subprocess.Popen(  # pylint: disable=consider-using-with
        ["/bin/true"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )
    _assert_failed_exchange_reaps(process, timeout=5.0, match="returncode")


def test_start_ready_kache_fails_and_cleans_up_a_child_that_exits(
    tmp_path: Path,
) -> None:
    """The starting helper reaps a child that never becomes ready.

    ``/bin/true`` execs and exits before it can echo, so the helper's own
    cleanup runs. The descriptor guard brackets the test and would fail it if
    the child or its pipes had been left behind.
    """
    with pytest.raises(AssertionError, match="returncode"):
        start_ready_kache(tmp_path, options=StandInOptions(source="/bin/true"))


def test_start_ready_kache_reaps_its_child_when_the_exchange_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The starting helper's handler kills, reaps and closes a failed child.

    The exchange is replaced with one that records the process and fails, so
    this test owns the handle the helper would otherwise keep to itself. It
    then asserts the reaping and closure the handler promises, which the
    ``pid`` path of :func:`await_ready` cannot show for this caller.
    """
    captured: dict[str, subprocess.Popen[bytes]] = {}

    def failing(
        process: subprocess.Popen[bytes], *args: object, **kwargs: object
    ) -> None:
        """Record the child and fail the exchange."""
        captured["process"] = process
        msg = "the exchange gave up"
        raise AssertionError(msg)

    monkeypatch.setattr(kache_stand_in, "await_ready", failing)
    with pytest.raises(AssertionError, match="the exchange gave up"):
        start_ready_kache(tmp_path)
    process = captured["process"]
    assert process.returncode is not None, "the helper reaped the child"
    assert process.stdin is not None and process.stdin.closed, "stdin closed"
    assert process.stdout is not None and process.stdout.closed, "stdout closed"


def test_start_ready_kache_times_out_and_reaps_a_real_child(tmp_path: Path) -> None:
    """A real readiness timeout through the helper reaps and closes its child.

    The copied shell reads the readiness line and then blocks on a second read,
    so the exchange times out for real rather than through an injected failure.
    The callback keeps the handle and the test asserts the reaping and closure
    the helper's handler owes the caller.
    """
    captured: dict[str, subprocess.Popen[bytes]] = {}

    def remember(process: subprocess.Popen[bytes]) -> None:
        """Keep the child the helper started."""
        captured["process"] = process

    with pytest.raises(AssertionError, match="did not echo"):
        start_ready_kache(
            tmp_path,
            options=StandInOptions(
                source="/bin/bash",
                arguments=("-c", "read -r _; read -r _"),
                timeout=0.2,
                on_started=remember,
            ),
        )
    process = captured["process"]
    assert process.returncode is not None, "the helper reaped the timed-out child"
    assert process.stdin is not None and process.stdin.closed, "stdin closed"
    assert process.stdout is not None and process.stdout.closed, "stdout closed"
