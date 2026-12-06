"""A kache-named process a test can hold open, and the checks that it is one.

The guard's executable test reads ``/proc/<pid>/exe``, so the only way to prove
it against a live process is to present one whose executable link is named
kache. The process must be a copy of a standalone program: on a host whose
coreutils is a multicall binary (uutils on Ubuntu 25.10 and later), a copied
applet dispatches on the name it was invoked as, does not recognize kache, and
exits at once.

The copy runs behind a pipe the test holds, so its lifetime is the test's to
end rather than a timer's. It echoes a readiness line before the guard reads
it, and :func:`assert_stand_in_is_running` states the precondition the guard's
positive assertion depends on. A failure then names the child's exit status and
executable link, so it reads as the stand-in going rather than as the guard
missing a process that was there.
"""

import contextlib
import dataclasses as dc
import os
import select
import signal
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed fixture argv, never a shell.
import time
import typing as typ
from pathlib import Path

from fake_cache_processes import kill_and_reap, reap_and_close_pipes
from kache_stray_fixture import named_kache_binary

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: What the stand-in echoes once it is running. ``sed -n p`` writes back
#: exactly what it is given, so the echo is proof that the process has exec'd
#: and is alive at the moment the guard is asked to read it.
READY_LINE = b"kache-guard-ready\n"

#: The longest wait for that echo. It bounds a host that never schedules the
#: child; the child is otherwise held open by the test, not by a timer.
READY_TIMEOUT_SECONDS = 10.0

#: The stand-in's arguments. ``-u`` writes each line through at once, so the
#: echo does not wait for a full output buffer, and ``-n p`` echoes every input
#: line once. ``sed`` reads until end of file, so the open write end holds it.
READY_ARGUMENTS = ("-u", "-n", "p")


@dc.dataclass(frozen=True, slots=True)
class StandInOptions:
    """How a readiness stand-in is started and observed.

    The defaults are the guard test's; a failure-path test overrides the ones
    it needs so its own scenario is the only difference between runs.

    Attributes
    ----------
    source : str
        The program to copy.
    name : str
        The name to give the copy; the guard tests use kache and the negative
        case uses a name the guard must not match.
    arguments : tuple[str, ...]
        The arguments the copy is started with.
    timeout : float
        The deadline for the readiness exchange, in seconds.
    on_started : Callable[[Popen[bytes]], None] or None
        Called with the child before the exchange runs, so a test can keep the
        handle the helper would otherwise own alone.
    """

    source: str = "/bin/sed"
    name: str = "kache"
    arguments: tuple[str, ...] = READY_ARGUMENTS
    timeout: float = READY_TIMEOUT_SECONDS
    on_started: cabc.Callable[[subprocess.Popen[bytes]], None] | None = None


def start_ready_kache(
    directory: Path, *, options: StandInOptions | None = None
) -> subprocess.Popen[bytes]:
    """Start a kache-named process whose lifetime the test controls.

    The child is a copy of ``sed`` behind a pipe the test holds. ``sed`` reads
    until its input reaches end of file, so keeping the write end open keeps
    the process alive for as long as the guard needs it, rather than for as
    long as a timer allows. The child echoes a readiness line before the caller
    asks the guard to read it, so a process that never started cannot be
    mistaken for one the guard failed to find.

    Parameters
    ----------
    directory : Path
        Where the copy that carries the kache name is placed.
    options : StandInOptions or None
        The program, arguments, deadline and start hook to use; ``None`` uses
        the guard test's defaults.

    Returns
    -------
    subprocess.Popen[bytes]
        The running child and the pipe that holds it open. The caller kills
        and reaps it with :func:`kill_and_reap`. A child that does not echo its
        readiness line fails the test, and is killed and reaped first.
    """
    chosen = StandInOptions() if options is None else options
    binary = named_kache_binary(directory, source=chosen.source, name=chosen.name)
    # The handle must outlive this helper: the caller owns the process and
    # reaps it after the guard has read it. The pipes are unbuffered so the
    # readiness line reaches the child at once, and so a child that has
    # already gone fails the write rather than a close during cleanup.
    process = subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv; pylint: disable=consider-using-with
        [str(binary), *chosen.arguments],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )
    try:
        if chosen.on_started is not None:
            chosen.on_started(process)
        await_ready(process, READY_LINE, chosen.timeout)
    except BaseException:
        kill_and_reap(process, timeout=10)
        raise
    return process


def await_ready(
    process: subprocess.Popen[bytes],
    line: bytes,
    timeout: float,
    *,
    pid: int | None = None,
) -> None:
    """Send a readiness line to a child and require the same line back.

    The whole exchange is bounded by one deadline. ``select`` only promises
    that *some* output is readable, so a child that writes part of the line and
    then stalls would block a plain ``readline`` for ever and the caller would
    never reach its cleanup. Accumulating under the deadline instead turns that
    stall into a failure with the partial echo named.

    Parameters
    ----------
    process : subprocess.Popen
        The child, started with both of its standard streams piped.
    line : bytes
        The line to send and expect echoed.
    timeout : float
        The deadline for the whole exchange, in seconds.
    pid : int or None
        A process to kill when the exchange fails, so the caller can reap it
        immediately. ``None`` leaves the child to the caller, which is right
        when the process handle itself is what holds it open.

    Raises
    ------
    AssertionError
        If the child's streams were not piped, if it has gone before the line
        is written, if the complete echo does not arrive, or if it carries
        anything else. Each of those means the child is not the running process
        the caller needs to show the guard.
    """
    stdin, stdout = process.stdin, process.stdout
    if stdin is None or stdout is None:
        msg = "the kache stand-in was not started with a pipe to hold it open"
        raise AssertionError(msg)
    try:
        stdin.write(line)
    except BrokenPipeError:
        _fail_ready(process, pid, "exited before it read its readiness line")
    received = b""
    deadline = time.monotonic() + timeout
    while len(received) < len(line):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _fail_ready(
                process,
                pid,
                f"did not echo its readiness line in {timeout}s; got {received!r}",
            )
        readable, _, _ = select.select([stdout], [], [], remaining)
        if not readable:
            continue
        # One read, bounded by what is still owed, so a partial line is kept
        # and the deadline above still applies to the rest of it.
        chunk = os.read(stdout.fileno(), len(line) - len(received))
        if not chunk:
            _fail_ready(process, pid, f"closed its output after {received!r}")
        received += chunk
    if received != line:
        _fail_ready(
            process, pid, f"echoed {received!r}, not the readiness line {line!r}"
        )


def _fail_ready(
    process: subprocess.Popen[bytes], pid: int | None, detail: str
) -> typ.NoReturn:
    """Build the failure and release the child when the caller asked for it.

    Parameters
    ----------
    process : subprocess.Popen
        The child the exchange was driven against.
    pid : int or None
        The child to kill and reap, or ``None`` to leave it to the caller.
    detail : str
        What went wrong with the readiness exchange.

    Raises
    ------
    AssertionError
        The failure, worded with the child's state.
    """
    message = stand_in_failure(process, detail)
    if pid is not None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        reap_and_close_pipes(process, timeout=10)
    raise AssertionError(message) from None


def assert_stand_in_is_running(process: subprocess.Popen[bytes]) -> None:
    """Require the child to be alive and its `/proc` executable to be kache.

    The guard's positive assertion would also fail if the process had gone, but
    it would not say which of the two happened. Checking here means a failure
    reads as the stand-in's own defect rather than as the guard missing a
    process that was there.

    Parameters
    ----------
    process : subprocess.Popen
        The child, already past its readiness exchange.

    Raises
    ------
    AssertionError
        If the child has exited, or if its executable link is not the copied
        kache binary.
    """
    returncode = process.poll()
    if returncode is not None:
        msg = stand_in_failure(process, "exited before the guard read it")
        raise AssertionError(msg)
    executable = readlink(Path(f"/proc/{process.pid}/exe"))
    name = None if executable is None else Path(executable).name
    if name != "kache":
        msg = stand_in_failure(process, f"is not named kache (exe={executable!r})")
        raise AssertionError(msg)


def stand_in_failure(process: subprocess.Popen[bytes], detail: str) -> str:
    """Word a failure with the child's own state, so a failure explains itself.

    A bare assertion only says the guard saw nothing, which reads like a guard
    defect. Naming the child's exit status and the executable ``/proc`` reports
    says whether the stand-in was still the running kache it was meant to be.

    Parameters
    ----------
    process : subprocess.Popen
        The child the caller was showing the guard.
    detail : str
        What went wrong with the readiness exchange.

    Returns
    -------
    str
        The assertion message.
    """
    returncode = process.poll()
    executable = readlink(Path(f"/proc/{process.pid}/exe"))
    return (
        f"the kache stand-in {detail}; "
        f"pid={process.pid} returncode={returncode!r} exe={executable!r}"
    )


def readlink(path: Path) -> str | None:
    """Read a symbolic link, or answer ``None`` when it cannot be read.

    Parameters
    ----------
    path : Path
        The link to read.

    Returns
    -------
    str or None
        The link's target, or ``None`` when the link has gone.

    Examples
    --------
    >>> readlink(Path("/nonexistent/exe")) is None
    True
    """
    try:
        return str(path.readlink())
    except OSError:
        return None
