"""The fake-kache leak mode: its marker, lifetime and cleanup.

The wrapper publishes a kache-named child's identifier before it runs the
compiler. These tests check the publication itself, the child's recorded
lifetime, and every cleanup path: a wrapper that fails after recording, one
that hangs, and one whose publication fails after the child has started.

The wrapper makes its ``/proc`` observation itself, as the child's parent,
because that is the one vantage point a hosted CI runner does not take away.
Reading a live process from outside is covered by the guard test instead.
"""

import contextlib
import os
import signal
import subprocess
import sys
import typing as typ
from pathlib import Path

import pytest
from fake_kache_module import FIXTURE, fake_kache
from harness_processes import pid_alive, wait_for
from kache_stray_fixture import named_kache_binary


class _LeakRun(typ.NamedTuple):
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


def _observe_leak(
    tmp_path: Path,
    compiler: list[str],
    *,
    wrapper_timeout: float = 30.0,
    compiler_marker: Path | None = None,
) -> _LeakRun:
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
    _LeakRun
        The recorded child's identifier and the wrapper's outcome. The child
        has been removed by the time this returns.
    """
    marker = tmp_path / "leaked.pid"
    env = _leak_environment(tmp_path, marker)
    wrapper = _start_leak_wrapper(env, compiler)
    timed_out = False
    compiler_pid: int | None = None
    leaked: int | None = None
    try:
        assert wait_for(marker.exists), "the leak mode recorded the child it started"
        leaked = int(marker.read_text(encoding="ascii"))
        if compiler_marker is not None:
            assert wait_for(compiler_marker.exists, timeout=30), "the compiler started"
            compiler_pid = int(compiler_marker.read_text(encoding="ascii"))
        try:
            wrapper.communicate(timeout=wrapper_timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(wrapper.pid, signal.SIGKILL)
            wrapper.communicate(timeout=30)
    finally:
        _stop_wrapper_group(wrapper, leaked)
    assert leaked is not None, "the marker names the process the wrapper started"
    return _LeakRun(
        leaked,
        None if timed_out else wrapper.returncode,
        timed_out,
        compiler_pid,
    )


def _leak_environment(tmp_path: Path, marker: Path) -> dict[str, str]:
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


def _start_leak_wrapper(
    env: dict[str, str], compiler: list[str]
) -> subprocess.Popen[bytes]:
    """Start the fake wrapper in its own session.

    The handle is owned by the caller and reaped by :func:`_stop_wrapper_group`,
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
    # The handle is the caller's to keep and reap; see _stop_wrapper_group.
    return subprocess.Popen(  # pylint: disable=consider-using-with
        [sys.executable, str(FIXTURE), *compiler],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _stop_wrapper_group(wrapper: subprocess.Popen[bytes], leaked: int | None) -> None:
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
    """
    if wrapper.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(wrapper.pid, signal.SIGKILL)
        wrapper.wait(timeout=30)
    if leaked is not None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(leaked, signal.SIGKILL)
        assert wait_for(lambda: not pid_alive(leaked), timeout=10), (
            "the observation removed the child it learned of"
        )


def _group_pids(pgid: int) -> set[int]:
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
    members: set[int] = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="ascii")
        except OSError:
            continue
        fields = stat.rsplit(")", 1)[1].split()
        if len(fields) > 2 and int(fields[2]) == pgid:
            members.add(int(entry.name))
    return members


def _ended(pid: int) -> bool:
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
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] == "Z"


def _has_exited(pid: int) -> bool:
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


@pytest.mark.parametrize("compiler_status", [0, 7], ids=["succeeds", "fails"])
def test_the_leak_mode_records_a_child_the_test_removes(
    tmp_path: Path, compiler_status: int
) -> None:
    """The leak produces the evidence the guard reads, and the test can remove it.

    The binary is copied rather than linked, and into a fresh directory, so the
    fixture can present the name the guard matches without ever writing through
    a path that might already be a symlink. It is a copy of ``bash`` held open
    on a FIFO the test owns, not a coreutils applet: where coreutils is a
    multicall binary the renamed applet exits at once, and the marker would
    name a process that had already gone.

    What is asserted is the fixture's own contract: it started a process whose
    executable is named ``kache`` and wrote that process's identifier to the
    marker. The fixture makes the ``/proc`` observation itself, as the child's
    parent, because that is the one vantage point a hosted CI runner does not
    take away -- a grandchild is not reliably observable from a test that only
    started the wrapper, even while the wrapper runs, and a test that reads it
    from there passes locally and fails on every hosted run. The observation
    reaching the test through the wrapper's exit status is deliberate: reading
    the name again from outside would reintroduce exactly the race the fixture
    just removed. Reading a live process is covered instead by
    ``test_kache_guard.test_the_guard_finds_a_real_process_named_kache_that_it_was_shown``,
    which starts and owns the process itself.

    The failing compiler case exercises a wrapper that exits non-zero after
    recording the child; the observation still recovers the identifier and
    removes the child. The wrapper's name check itself is proved by
    ``test_the_leak_mode_rejects_a_child_that_does_not_present_kache``, whose
    child can never satisfy it.
    """
    compiler = [sys.executable, "-c", f"raise SystemExit({compiler_status})"]
    run = _observe_leak(tmp_path, compiler)
    assert not run.timed_out, "the wrapper finished within the timeout"
    assert run.status == compiler_status, "the wrapper relays the compiler status"
    assert run.pid > 0, "the marker names the process the wrapper started"


def test_a_wrapper_that_hangs_is_killed_and_its_child_removed(tmp_path: Path) -> None:
    """A wrapper timeout still removes the child the marker records.

    The compiler publishes its own pid and sleeps past the observation's
    timeout, so the wrapper is still running when the wait expires and the
    compiler is known to be running. The observation kills the wrapper's
    session, which is what ends the compiler, and the test asserts that exact
    process has ended. The bounded run returns rather than hanging in
    ``Popen.__exit__``.
    """
    compiler_marker = tmp_path / "compiler.pid"
    script = (
        "import os, pathlib, time; "
        f"marker = pathlib.Path({str(compiler_marker)!r}); "
        "pending = marker.with_suffix('.pending'); "
        "pending.write_text(str(os.getpid()), encoding='ascii'); "
        "pending.replace(marker); "
        "time.sleep(10)"
    )
    run = _observe_leak(
        tmp_path,
        [sys.executable, "-c", script],
        wrapper_timeout=0.2,
        compiler_marker=compiler_marker,
    )
    assert run.timed_out, "the wrapper outlived the observation's timeout"
    assert run.status is None, "a killed wrapper has no exit status"
    assert run.compiler_pid is not None, "the compiler published its identifier"
    compiler_pid = run.compiler_pid
    assert wait_for(lambda: _ended(compiler_pid), timeout=10), (
        "the timeout path ended the compiler"
    )


def test_publishing_a_marker_exposes_only_complete_content(tmp_path: Path) -> None:
    """A published marker is complete, and no pending file is left behind."""
    marker = tmp_path / "leaked.pid"
    fake_kache.publish_pid(marker, 4242)
    assert marker.read_text(encoding="ascii") == "4242\n", "the marker is complete"
    assert not (tmp_path / "leaked.pid.pending").exists(), "no pending file remains"


def test_publishing_a_marker_uses_atomic_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Publication goes through replacement, so a refusal leaves no marker.

    A direct ``write_text`` implementation would create the marker before the
    failure and fail this assertion.
    """
    marker = tmp_path / "leaked.pid"

    def refuse(self: Path, target: str | Path) -> Path:
        """Refuse the replacement the publication depends on."""
        msg = "replace refused"
        raise OSError(msg)

    monkeypatch.setattr(Path, "replace", refuse)
    with pytest.raises(OSError, match="replace refused"):
        fake_kache.publish_pid(marker, 4242)
    assert not marker.exists(), "nothing was published"


def test_the_leak_mode_rejects_a_child_that_does_not_present_kache(
    tmp_path: Path,
) -> None:
    """A child whose executable link is not kache is never recorded.

    The stand-in is a script named kache, so its executable link names the
    interpreter rather than the file. The wrapper's name check can therefore
    never pass for it: it times out, exits non-zero, and writes no marker. A
    wrapper that skipped that check would record the child and exit zero.
    """
    marker = tmp_path / "leaked.pid"
    env = _leak_environment(tmp_path, marker)
    stand_in = tmp_path / "kache"
    stand_in.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
    stand_in.chmod(0o755)
    env["FAKE_KACHE_LEAK_BINARY"] = str(stand_in)
    wrapper = _start_leak_wrapper(env, [sys.executable, "-c", "pass"])
    try:
        wrapper.communicate(timeout=30)
    finally:
        _stop_wrapper_group(wrapper, None)
    assert wrapper.returncode not in {0, None}, "the wrapper refused the child"
    assert not marker.exists(), "the marker was never written"


def test_a_failed_marker_publication_stops_the_child_and_reaps(
    tmp_path: Path,
) -> None:
    """A publication that fails after the child starts still leaves nothing.

    The marker's parent does not exist, so the fixture fails its publication
    after starting the FIFO-blocked child. The missing-pid cleanup signals the
    wrapper's group, which is the only handle on that child, before reaping
    the wrapper.
    """
    marker = tmp_path / "absent" / "leaked.pid"
    env = _leak_environment(tmp_path, marker)
    wrapper = _start_leak_wrapper(env, [sys.executable, "-c", "pass"])
    try:
        assert wait_for(
            lambda: bool(_group_pids(wrapper.pid) - {wrapper.pid}), timeout=30
        ), "the child joined the wrapper's group"
        assert wait_for(lambda: _has_exited(wrapper.pid), timeout=30), (
            "the wrapper failed its publication"
        )
    finally:
        _stop_wrapper_group(wrapper, None)
    assert not marker.exists(), "the marker was never published"
    assert wrapper.returncode not in {0, None}, "the wrapper reported the failure"
    assert wait_for(lambda: not _group_pids(wrapper.pid), timeout=10), (
        "the group was emptied"
    )
