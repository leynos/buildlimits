"""Support for the fake-kache leak-mode tests.

These helpers start the wrapper in its own session, wait for the marker it
publishes, and clean up every process it leaves behind: the recorded child,
the wrapper, and the group the wrapper leads. A failure path that reaps the
wrapper but not its group is the defect this support exists to expose.
"""

import contextlib
import os
import signal
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed fixture argv, never a shell.
import sys
import typing as typ
from pathlib import Path

from fake_kache_module import FIXTURE
from harness_processes import pid_alive, wait_for
from kache_stray_fixture import named_kache_binary


class LeakRun(typ.NamedTuple):
    """One observation of the leak mode's marker and the wrapper's outcome.

    Attributes
    ----------
    pid : int
        The child the wrapper recorded.
    status : int or None
        The wrapper's exit status, or ``None`` when it had to be killed.
    timed_out : bool
        Whether the wrapper outlived the observation's timeout.
    compiler_pid : int or None
        The compiler's own identifier, when the test asked it to publish one.
    """

    pid: int
    status: int | None
    timed_out: bool
    compiler_pid: int | None = None


def observe_leak(
    tmp_path: Path,
    compiler: list[str],
    *,
    wrapper_timeout: float = 30.0,
    compiler_marker: Path | None = None,
) -> LeakRun:
    """Run the leak mode, then remove the child it recorded, whatever happened.

    The marker is read as soon as it appears, before the wrapper is waited for,
    so a wrapper that fails or hangs after recording the child still yields
    the identifier the cleanup needs. The wrapper runs in its own session so a
    timeout can kill it together with its compiler; the recorded child is
    killed explicitly either way, and the observation waits for it to vanish.

    Parameters
    ----------
    tmp_path : Path
        The test's private directory.
    compiler : list[str]
        The compiler argv the wrapper runs after the leak.
    wrapper_timeout : float
        Seconds to allow the wrapper to finish.
    compiler_marker : Path or None
        Where the compiler publishes its own identifier. When given, the
        observation waits for it before starting the timeout, so the compiler
        is known to be running when the timeout is taken.

    Returns
    -------
    LeakRun
        The recorded child's identifier and the wrapper's outcome. The child
        has been removed by the time this returns.

    Raises
    ------
    AssertionError
        If the marker or the compiler's readiness record never appears.
    """
    marker = tmp_path / "leaked.pid"
    env = leak_environment(tmp_path, marker)
    wrapper = start_leak_wrapper(env, compiler)
    timed_out = False
    compiler_pid: int | None = None
    leaked: int | None = None
    try:
        if not wait_for(marker.exists):
            msg = "the leak mode recorded the child it started"
            raise AssertionError(msg)
        leaked = int(marker.read_text(encoding="ascii"))
        if compiler_marker is not None:
            if not wait_for(compiler_marker.exists, timeout=30):
                msg = "the compiler started"
                raise AssertionError(msg)
            compiler_pid = int(compiler_marker.read_text(encoding="ascii"))
        try:
            wrapper.communicate(timeout=wrapper_timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(wrapper.pid, signal.SIGKILL)
            wrapper.communicate(timeout=30)
    finally:
        stop_wrapper_group(wrapper, leaked)
    if leaked is None:
        msg = "the marker names the process the wrapper started"
        raise AssertionError(msg)
    return LeakRun(
        leaked,
        None if timed_out else wrapper.returncode,
        timed_out,
        compiler_pid,
    )


def leak_environment(tmp_path: Path, marker: Path) -> dict[str, str]:
    """Build the environment that switches the fixture's leak mode on.

    Parameters
    ----------
    tmp_path : Path
        The test's private directory; the copy and the FIFO live here.
    marker : Path
        The file the wrapper publishes the child's identifier to.

    Returns
    -------
    dict[str, str]
        The wrapper's environment.
    """
    binary = named_kache_binary(tmp_path, source="/bin/bash")
    fifo = tmp_path / "leaked.fifo"
    os.mkfifo(fifo)
    return {
        **os.environ,
        "FAKE_KACHE_LEAK_DAEMON": str(marker),
        "FAKE_KACHE_LEAK_BINARY": str(binary),
        "FAKE_KACHE_LEAK_FIFO": str(fifo),
    }


def start_leak_wrapper(
    env: dict[str, str], compiler: list[str]
) -> subprocess.Popen[bytes]:
    """Start the fake wrapper in its own session.

    The handle is owned by the caller and reaped by :func:`stop_wrapper_group`,
    so it cannot be a ``with`` block: the context manager waits without a
    timeout, which is the hang the observation exists to survive.

    Parameters
    ----------
    env : dict[str, str]
        The wrapper's environment.
    compiler : list[str]
        The compiler argv the wrapper runs after the leak.

    Returns
    -------
    subprocess.Popen[bytes]
        The wrapper, in a session whose process group leads with its pid.
    """
    # The handle is the caller's to keep and reap; see stop_wrapper_group.
    return subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv; pylint: disable=consider-using-with
        [sys.executable, str(FIXTURE), *compiler],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def stop_wrapper_group(wrapper: subprocess.Popen[bytes], leaked: int | None) -> None:
    """Kill the wrapper's group while its pid is ours, then reap the wrapper.

    A pid is not reused until its process is reaped, so signalling the group
    before any wait cannot hit a recycled group. When no identifier was
    recorded, the group is the only handle on the FIFO child.

    Parameters
    ----------
    wrapper : subprocess.Popen
        The wrapper, started in its own session.
    leaked : int or None
        The child the marker recorded, when there is one.

    Raises
    ------
    AssertionError
        If the recorded child is still alive when the wait expires.
    """
    # A reaped wrapper is deliberately not signalled: its pid can be reused by
    # an unrelated group. The compilers these observations run are leaves, so a
    # descendant cannot outlive the wrapper and need a late group signal.
    if wrapper.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(wrapper.pid, signal.SIGKILL)
        wrapper.wait(timeout=30)
    if leaked is not None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(leaked, signal.SIGKILL)
        if not wait_for(lambda: not pid_alive(leaked), timeout=10):
            msg = "the observation removed the child it learned of"
            raise AssertionError(msg)


def group_pids(pgid: int) -> set[int]:
    """List the processes in a process group.

    Parameters
    ----------
    pgid : int
        The group identifier.

    Returns
    -------
    set[int]
        The member process identifiers, including zombies.
    """
    # ``stat`` carries the process group third, after state and parent pid.
    pgrp_field = 2
    members: set[int] = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_bytes()
        except OSError:
            continue
        # Read bytes: the comm field may hold bytes that are not valid ASCII.
        fields = stat.rsplit(b")", 1)[1].split()
        if len(fields) > pgrp_field and int(fields[pgrp_field]) == pgid:
            members.add(int(entry.name))
    return members


def ended(pid: int) -> bool:
    """Report whether a process has ended, treating a zombie as ended.

    A missing ``/proc`` entry is proof that the pid has gone. Any other read
    error is not: the caller keeps waiting rather than accepting an unreadable
    status as evidence of exit.

    Parameters
    ----------
    pid : int
        The process to observe.

    Returns
    -------
    bool
        Whether the process has gone or is a zombie.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return stat.rsplit(b")", 1)[1].split()[0] == b"Z"


def has_exited(pid: int) -> bool:
    """Report whether a child has exited without reaping it.

    ``waitid`` with ``WNOWAIT`` observes the exit while keeping the pid
    allocated, so the group can still be signalled safely afterwards.

    Parameters
    ----------
    pid : int
        The child to observe.

    Returns
    -------
    bool
        Whether the child has exited.
    """
    try:
        info = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
    except ChildProcessError:
        return True
    return info is not None
