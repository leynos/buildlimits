"""The kache stand-in reproduces the wrapper and daemon shapes acceptance needs.

ADR 006 requires an admitted group to be pointed at a daemon that is already
answering and never to leave one of its own behind. The fixture must therefore
stand in for both halves of that model: a status document that names the
endpoint the supervisor probed, so a daemon answering somewhere else is not
mistaken for the configured one, and a compiler that runs as the wrapper's own
child, so a group's cancellation is what removes it.

The leak mode is checked at the one vantage point that is reliable on a hosted
runner: the wrapper, as the child's parent, confirms the executable is *named*
kache before it records the identifier a scenario reads.
"""

import contextlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import typing as typ
from pathlib import Path

import pytest
from fake_cache_processes import kill_and_reap, start_bound
from harness_processes import pid_alive, wait_for
from kache_stray_fixture import named_kache_binary

if typ.TYPE_CHECKING:
    import collections.abc as cabc

FIXTURE = Path(__file__).parent / "fixtures" / "fake_kache.py"

_SPEC = importlib.util.spec_from_file_location("fake_kache", FIXTURE)
assert _SPEC is not None and _SPEC.loader is not None, (
    "the fixture module must be loadable by path"
)
fake_kache = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(fake_kache)


def _daemon(socket_path: Path) -> subprocess.Popen[bytes]:
    """Start the fixture daemon on a private socket.

    Parameters
    ----------
    socket_path : Path
        The socket the daemon is told to bind.

    Returns
    -------
    subprocess.Popen[bytes]
        The running daemon. Prefer :func:`_running_daemon`, which reaps it.
    """
    env = {**os.environ, "KACHE_SOCKET_PATH": str(socket_path)}
    # The handle deliberately outlives this helper so the caller can probe the
    # daemon and then stop it.
    return start_bound(
        [sys.executable, str(FIXTURE), "daemon", "run"],
        env,
        socket_path,
        stderr=subprocess.DEVNULL,
    )


def _envelope(**body: object) -> dict[str, object]:
    """Wrap a daemon status body in kache's versioned ``--json`` envelope.

    The values are written out rather than read from the fixture so the test
    pins the contract the supervisor reads independently of the fixture's own
    constants. ``success`` is the command's, not the daemon's: it stays true
    when no daemon is running, which is what makes the probe safe to poll.
    """
    return {
        "schema_version": 1,
        "command": "daemon-status",
        "success": True,
        **body,
    }


def _status(
    socket: str | None, capsys: pytest.CaptureFixture[str]
) -> dict[str, object]:
    """Run the fixture's status probe and decode the document it printed."""
    assert fake_kache.status(socket) == 0, (
        "a stopped daemon is a document, not a probe failure"
    )
    return json.loads(capsys.readouterr().out)


def test_a_stopped_daemon_is_reported_in_the_document(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Absence is a field, so the probe can run on every admission cycle."""
    assert _status(None, capsys) == _envelope(daemon_running=False), (
        "an unset socket names no daemon and echoes none"
    )
    assert fake_kache.is_running(None) is False, "no socket is never running"
    assert fake_kache.is_running("/nonexistent/kache.sock") is False, (
        "an unreachable socket is not running"
    )


@contextlib.contextmanager
def _running_daemon(socket_path: Path) -> cabc.Generator[subprocess.Popen[bytes]]:
    """Run the fixture daemon on ``socket_path`` for the body of the block.

    Parameters
    ----------
    socket_path : Path
        The socket the daemon is told to bind and the block probes.

    Yields
    ------
    subprocess.Popen[bytes]
        The running daemon, reaped when the block ends however it ends.
    """
    daemon = _daemon(socket_path)
    try:
        yield daemon
    finally:
        kill_and_reap(daemon, timeout=10)


def test_a_running_daemon_echoes_the_socket_it_was_probed_on(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The socket field is what lets a supervisor trust the answer it read."""
    socket_path = tmp_path / "kache.sock"
    with _running_daemon(socket_path):
        document = _status(str(socket_path), capsys)
        assert document == _envelope(daemon_running=True, socket=str(socket_path)), (
            "the document names the daemon's endpoint"
        )


def test_a_daemon_answering_elsewhere_does_not_vouch_for_the_configured_socket(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A daemon on another endpoint must read as unavailable.

    This is the case a bare "is anything running" probe gets wrong: another
    harness's daemon, or a stale one, answers while the configured endpoint is
    dead, and every group composed against it would queue behind the wrong
    store.
    """
    serving = tmp_path / "serving.sock"
    configured = tmp_path / "configured.sock"
    with _running_daemon(serving):
        document = _status(str(configured), capsys)
        assert document == _envelope(daemon_running=False, socket=str(configured)), (
            "the probe reports its own endpoint, not the one that answered"
        )


def test_the_compiler_is_the_wrappers_own_child(tmp_path: Path) -> None:
    """A cancelled group removes the compiler because kache is its parent.

    The wrapper must not ``exec`` the compiler: a replaced wrapper would leave
    the compiler as the group leader with nothing left to relay its status.
    """
    reported = tmp_path / "parent"
    script = (
        "import os, pathlib, sys; "
        "pathlib.Path(sys.argv[1]).write_text(str(os.getppid()), encoding='ascii')"
    )
    with subprocess.Popen(
        [sys.executable, str(FIXTURE), sys.executable, "-c", script, str(reported)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, f"the compiler succeeded: {stderr}"
        assert not stdout and not stderr, "the wrapper invents no output"
        assert int(reported.read_text(encoding="ascii")) == process.pid, (
            "the compiler's parent is the wrapper, so the compiler stays in its group"
        )


def test_the_wrapper_relays_the_compiler_streams_and_status() -> None:
    """Compilers talk to the caller through kache, including when they fail."""
    process = subprocess.run(
        [
            sys.executable,
            str(FIXTURE),
            sys.executable,
            "-c",
            "import sys; print('built'); sys.stderr.write('warning\\n'); sys.exit(7)",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert process.returncode == 7, "the compiler's failure status is relayed verbatim"
    assert process.stdout == "built\n", "standard output is relayed"
    assert process.stderr == "warning\n", "standard error is relayed"


@pytest.mark.parametrize("compiler_status", [0, 7], ids=["succeeds", "fails"])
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
    """

    pid: int
    status: int | None
    timed_out: bool


def _observe_leak(
    tmp_path: Path, compiler: list[str], *, wrapper_timeout: float = 30.0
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
    leaked: int | None = None
    try:
        assert wait_for(marker.exists), "the leak mode recorded the child it started"
        leaked = int(marker.read_text(encoding="ascii"))
        try:
            wrapper.communicate(timeout=wrapper_timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(wrapper.pid, signal.SIGKILL)
            wrapper.communicate(timeout=30)
    finally:
        _stop_wrapper_group(wrapper, leaked)
    assert leaked is not None, "the marker names the process the wrapper started"
    return _LeakRun(leaked, None if timed_out else wrapper.returncode, timed_out)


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
    removes the child.
    """
    compiler = [sys.executable, "-c", f"raise SystemExit({compiler_status})"]
    run = _observe_leak(tmp_path, compiler)
    assert not run.timed_out, "the wrapper finished within the timeout"
    assert run.status == compiler_status, "the wrapper relays the compiler status"
    assert run.pid > 0, "the marker names the process the wrapper started"


def test_a_wrapper_that_hangs_is_killed_and_its_child_removed(tmp_path: Path) -> None:
    """A wrapper timeout still removes the child the marker records.

    The compiler sleeps past the observation's timeout, so the wrapper is still
    running when the wait expires. The observation kills the wrapper's session
    and the recorded child, and the bounded run returns rather than hanging in
    ``Popen.__exit__``.
    """
    compiler = [sys.executable, "-c", "import time; time.sleep(10)"]
    run = _observe_leak(tmp_path, compiler, wrapper_timeout=0.2)
    assert run.timed_out, "the wrapper outlived the observation's timeout"
    assert run.status is None, "a killed wrapper has no exit status"


def test_publishing_a_marker_exposes_only_complete_content(tmp_path: Path) -> None:
    """A published marker is complete, and no pending file is left behind."""
    marker = tmp_path / "leaked.pid"
    fake_kache.publish_pid(marker, 4242)
    assert marker.read_text(encoding="ascii") == "4242\n", "the marker is complete"
    assert not (tmp_path / "leaked.pid.pending").exists(), "no pending file remains"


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
    assert not _group_pids(wrapper.pid), "the group was emptied"
