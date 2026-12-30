"""Exercise the ADR 023 adapter process boundary under stderr backpressure.

The scripted transport and live supervisor check admission and lease lifetime
while the optional companion wrapper checks external progress ownership.
"""

import contextlib
import fcntl
import typing as typ
from os import close, environ, pipe, write
from pathlib import Path
from socket import AF_UNIX, socket
from subprocess import DEVNULL, Popen, run
from sys import executable
from time import sleep

import pytest
from harness_processes import kill_group
from harness_units import user_manager_available
from pytest_bdd import given, scenarios, then, when
from systemd_harness import Harness, wait_for

from buildlimits import adapter, protocol
from buildlimits.admission import Admission
from buildlimits.effects import ReturnToken
from buildlimits.framing import recv_frame

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@pytest.fixture
def stalled() -> cabc.Iterator[int]:
    """Fill a blocking stderr pipe before spawning the adapter.

    Yields
    ------
    int
        The write end while the reader remains idle.
    """
    reader, writer = pipe()
    try:
        write(writer, bytes(fcntl.fcntl(writer, fcntl.F_GETPIPE_SZ)))
        yield writer
    finally:
        close(writer)
        close(reader)


def test_refusal_exits_despite_stalled_stderr(tmp_path: Path, stalled: int) -> None:
    """An unavailable supervisor and full pipe cannot strand the adapter."""
    result = run(
        [executable, "-m", "buildlimits.adapter", "/bin/true"],
        env={
            **environ,
            "BUILD_LIMITS_SOCKET": str(tmp_path / "missing"),
            "BUILD_LIMITS_UNAVAILABLE_SECS": "0.3",
            "BUILD_LIMITS_HEARTBEAT_SECS": "0.1",
        },
        stderr=stalled,
        timeout=5,
        check=False,
    )
    assert result.returncode == adapter.FAILURE_STATUS, "bounded admission failure"


def _exchange(conn: socket, lease: int, lease_path: Path) -> None:
    """Run a stand-in compiler with a fixture ledger and a real tree lease."""
    frame = recv_frame(conn)
    assert frame is not None, "the adapter submitted a request"
    body, descriptors = frame
    with contextlib.ExitStack() as stack:
        for fd in descriptors:
            stack.callback(close, fd)
        request = protocol.decode_request(body)
        assert isinstance(request, protocol.CompileRequest), (
            "only a compiler is requested"
        )
        assert lease not in request.fd_targets, "keep the lease out of the compiler"
        assert request.argv == tuple(COMPILER), "preserve compiler arguments"
        ledger = Admission()
        ledger.submit(1)
        ledger.token_arrived(b"+")
        conn.sendall(protocol.encode_reply(protocol.Admitted("g1", False)))
        _assert_lease_is_held(lease_path)
        result = run(COMPILER, timeout=5, check=False)
        assert ledger.counts().held == 1, (
            "the fixture ledger retains its synthetic grant during the command"
        )
        status = protocol.Exit(code=result.returncode)
        ledger.leader_exited("g1", status)
        effects = ledger.group_emptied("g1")
        assert ReturnToken(b"+") in effects, (
            "the fixture ledger returns its grant after completion"
        )
        assert not ledger.counts().held, (
            "the fixture ledger holds no grant after its empty-group event"
        )
        conn.sendall(protocol.encode_reply(protocol.Finished(status)))


COMPILER = [
    executable,
    "-c",
    "import time; time.sleep(0.5); raise SystemExit(7)",
    "--crate-name",
    "shared_probe",
]
WRAPPER = environ.get("BUILDLIMITS_PROGRESS_WRAPPER")


@pytest.mark.parametrize("prefix", [(), (WRAPPER,)] if WRAPPER else [()])
def test_stalled_completion_preserves_ownership(
    tmp_path: Path, stalled: int, prefix: tuple[str, ...]
) -> None:
    """The real adapter exits even when its active pulse cannot drain."""
    _run_adapter(tmp_path, stalled, prefix)


def _run_adapter(tmp_path: Path, stderr: int, prefix: tuple[str, ...]) -> None:
    """Run the adapter against a socket peer and check lease and exit ownership."""
    with (
        socket(AF_UNIX) as listener,
        (tmp_path / "lock").open("w") as lease,
    ):
        lease_fd = lease.fileno()
        path = str(tmp_path / "socket")
        listener.bind(path)
        listener.listen()
        listener.settimeout(10)
        fcntl.flock(lease, fcntl.LOCK_SH)
        env = {
            **environ,
            "BUILD_LIMITS_SOCKET": path,
            "BUILD_LIMITS_HEARTBEAT_SECS": "0.1",
            "RUSTC_HEARTBEAT_OWNER": "external",
            "RUST_CLEANUP_LEASE_FDS": str(lease_fd),
        }
        with Popen(
            [*prefix, executable, "-m", "buildlimits.adapter", *COMPILER],
            env=env,
            stderr=stderr,
            pass_fds=(lease_fd,),
        ) as child:
            try:
                lease.close()
                conn, _address = listener.accept()
                with conn:
                    conn.settimeout(5)
                    _exchange(conn, lease_fd, tmp_path / "lock")
                assert child.wait(timeout=5) == 7, "the compiler controls exit"
            finally:
                if child.poll() is None:
                    child.kill()
    with (tmp_path / "lock").open("r") as cleaner:
        fcntl.flock(cleaner, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _assert_lease_is_held(path: Path) -> None:
    """Verify a separate cleaner cannot take the live adapter lock."""
    with path.open("r") as cleaner, pytest.raises(BlockingIOError):
        fcntl.flock(cleaner, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _stop_child(process: Popen[bytes]) -> None:
    """Terminate a stalled fixture before Popen waits for its exit."""
    if process.poll() is None:
        kill_group(process)
        process.wait(timeout=10)


@pytest.mark.systemd_user
@pytest.mark.skipif(
    not user_manager_available(), reason="needs an opted-in systemd user manager"
)
@pytest.mark.timeout(60)
def test_real_supervisor_keeps_token_and_lease_during_stderr_backpressure(
    tmp_path: Path,
) -> None:
    """A blocked progress writer cannot release real admission or lease state."""
    harness = Harness(1)
    read_end, write_end = pipe()
    lease_path = tmp_path / "build.lock"
    lease = lease_path.open("w")
    try:
        stack = contextlib.ExitStack()
        pipe_size = fcntl.fcntl(write_end, fcntl.F_GETPIPE_SZ)
        assert write(write_end, b"x" * pipe_size) == pipe_size, (
            "the adapter starts with a full stderr pipe"
        )
        fcntl.flock(lease, fcntl.LOCK_SH)
        harness.start()
        env = {
            **harness.env,
            "BUILD_LIMITS_HEARTBEAT_SECS": "0.1",
            "RUST_CLEANUP_LEASE_FDS": str(lease.fileno()),
        }
        process = stack.enter_context(
            Popen(
                [
                    str(harness.adapter),
                    executable,
                    "-c",
                    "import time; time.sleep(1)",
                    "--crate-name",
                    "shared_probe",
                ],
                cwd=harness.work,
                env=env,
                stdin=DEVNULL,
                stdout=DEVNULL,
                stderr=write_end,
                pass_fds=(lease.fileno(),),
                start_new_session=True,
            )
        )
        stack.callback(_stop_child, process)
        close(write_end)
        write_end = -1
        lease.close()
        assert wait_for(lambda: harness.status()["held"] == 1), harness.journal()
        sleep(0.25)
        assert process.poll() is None, "compiler remains live with a blocked pulse"
        assert harness.status()["held"] == 1, "real supervisor retains the token"
        _assert_lease_is_held(lease_path)
        assert process.wait(timeout=10) == 0, "adapter exits after the compiler"
        assert wait_for(lambda: harness.status()["held"] == 0), harness.journal()
        assert harness.free_tokens() == 1, "the real token returns after completion"
        with lease_path.open("r") as cleaner:
            fcntl.flock(cleaner, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        if write_end >= 0:
            close(write_end)
        close(read_end)
        if not lease.closed:
            lease.close()
        stack.close()
        harness.close()


@pytest.mark.skipif(
    not WRAPPER, reason="set BUILDLIMITS_PROGRESS_WRAPPER to notdeadyet"
)
@pytest.mark.parametrize("external", [False, True])
def test_wrapper_ownership(*, external: bool) -> None:
    """Only the standalone owner emits pulses for a compiler invocation."""
    assert WRAPPER, "the caller provides a real wrapper"
    result = run(
        [WRAPPER, *COMPILER],
        env={
            "PATH": environ["PATH"],
            "RUSTC_HEARTBEAT_SECS": "0.1",
            "RUSTC_HEARTBEAT_OWNER": "external" if external else "standalone",
        },
        timeout=10,
        capture_output=True,
        check=False,
        text=True,
    )
    assert result.returncode == 7, "preserve compiler exit"
    if external:
        assert not result.stderr, "the external owner alone supplies progress"
    else:
        shared_active_contract(standalone_pulse(), result.stderr.splitlines()[0])


scenarios("features/compiler_progress.feature")


@given("the standalone wrapper's active pulse", target_fixture="reference")
def standalone_pulse() -> str:
    """Supply the overlapping diagnostic from agent-helper-scripts #347.

    Returns
    -------
    str
        The reference pulse including its original timestamp.
    """
    # Captured with agent-helper-scripts notdeadyet (issue 347), revision
    # 95fc0d22fd183fd6ab0594bccc6d33498fd0c3c9, using COMPILER and 0.1 s.
    return (
        # The captured timestamp is illustrative and is never compared.
        (Path(__file__).parent / "fixtures" / "standalone-pulse.txt")
        .read_text()
        .strip()
    )


@when("the adapter runs for the shared interval", target_fixture="pulse")
def adapter_pulse(tmp_path: Path) -> str:
    """Capture a real active pulse from the managed adapter subprocess.

    Returns
    -------
    str
        The first active pulse after the supervisor admits the stand-in compiler.
    """
    with (tmp_path / "stderr").open("w+") as stream:
        _run_adapter(tmp_path, stream.fileno(), ())
        stream.seek(0)
        return next(line for line in stream if line.startswith("[rustc-heartbeat]"))


@then("both identify the active crate without claiming queue state")
def shared_active_contract(reference: str, pulse: str | None) -> None:
    """Check only the facts observable by both producers."""
    for line in (reference, pulse):
        assert line and line.startswith("[rustc-heartbeat] "), "active prefix"
        assert "shared_probe" in line and "still compiling" in line, "active crate"
        assert "[build-limits]" not in line and "ahead" not in line, "no queue facts"
