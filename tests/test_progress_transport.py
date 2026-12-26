"""Adapter process boundaries under stderr backpressure."""

import contextlib
import fcntl
import os
import socket
import subprocess
import sys
import typing as typ
from pathlib import Path

import pytest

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
    reader, writer = os.pipe()
    try:
        os.write(writer, bytes(fcntl.fcntl(writer, fcntl.F_GETPIPE_SZ)))
        yield writer
    finally:
        os.close(writer)
        os.close(reader)


def test_refusal_exits_despite_stalled_stderr(tmp_path: Path, stalled: int) -> None:
    """An unavailable supervisor and full pipe cannot strand the adapter."""
    result = subprocess.run(
        [sys.executable, "-m", "buildlimits.adapter", "/bin/true"],
        env={
            **os.environ,
            "BUILD_LIMITS_SOCKET": str(tmp_path / "missing"),
            "BUILD_LIMITS_UNAVAILABLE_SECS": "0.3",
            "BUILD_LIMITS_HEARTBEAT_SECS": "0.1",
        },
        stderr=stalled,
        timeout=5,
        check=False,
    )
    assert result.returncode == adapter.FAILURE_STATUS, "bounded admission failure"


def _exchange(conn: socket.socket, lease: int) -> None:
    """Run a bounded stand-in compiler while holding a real admission grant."""
    frame = recv_frame(conn)
    assert frame is not None, "the adapter submitted a request"
    body, descriptors = frame
    with contextlib.ExitStack() as stack:
        for fd in descriptors:
            stack.callback(os.close, fd)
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
        result = subprocess.run(COMPILER, timeout=5, check=False)
        assert ledger.counts().held == 1, "retain capacity until verified completion"
        status = protocol.Exit(code=result.returncode)
        ledger.leader_exited("g1", status)
        effects = ledger.group_emptied("g1")
        assert ReturnToken(b"+") in effects, "return the grant after completion"
        assert not ledger.counts().held, "the blocked writer owns no grant"
        conn.sendall(protocol.encode_reply(protocol.Finished(status)))


COMPILER = [
    sys.executable,
    "-c",
    "import time; time.sleep(0.5); raise SystemExit(7)",
    "--crate-name",
    "shared_probe",
]
WRAPPER = os.environ.get("BUILDLIMITS_PROGRESS_WRAPPER")


@pytest.mark.parametrize("prefix", [(), (WRAPPER,)] if WRAPPER else [()])
def test_stalled_completion_preserves_ownership(
    tmp_path: Path, stalled: int, prefix: tuple[str, ...]
) -> None:
    """The real adapter exits even when its active pulse cannot drain."""
    with (
        socket.socket(socket.AF_UNIX) as listener,
        (tmp_path / "lock").open("w") as lease,
    ):
        path = str(tmp_path / "socket")
        listener.bind(path)
        listener.listen()
        listener.settimeout(10)
        fcntl.flock(lease, fcntl.LOCK_SH)
        env = {
            **os.environ,
            "BUILD_LIMITS_SOCKET": path,
            "BUILD_LIMITS_HEARTBEAT_SECS": "0.1",
            "RUSTC_HEARTBEAT_OWNER": "external",
            "RUST_CLEANUP_LEASE_FDS": str(lease.fileno()),
        }
        with subprocess.Popen(
            [*prefix, sys.executable, "-m", "buildlimits.adapter", *COMPILER],
            env=env,
            stderr=stalled,
            pass_fds=(lease.fileno(),),
        ) as child:
            try:
                conn, _address = listener.accept()
                with conn:
                    conn.settimeout(5)
                    _exchange(conn, lease.fileno())
                assert child.wait(timeout=5) == 7, "the compiler controls exit"
            finally:
                if child.poll() is None:
                    child.kill()
        with (tmp_path / "lock").open("r") as cleaner, pytest.raises(BlockingIOError):
            fcntl.flock(cleaner, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with (tmp_path / "lock").open("r") as cleaner:
        fcntl.flock(cleaner, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.skipif(
    not WRAPPER, reason="set BUILDLIMITS_PROGRESS_WRAPPER to notdeadyet"
)
@pytest.mark.parametrize("external", [False, True])
def test_wrapper_ownership(*, external: bool) -> None:
    """Only the standalone owner emits pulses for a compiler invocation."""
    assert WRAPPER, "the caller provides a real wrapper"
    result = subprocess.run(
        [WRAPPER, *COMPILER],
        env={
            "PATH": os.environ["PATH"],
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
        from buildlimits.heartbeat import Heartbeat

        clock = [0.0]
        beat = Heartbeat("shared_probe", 0.1, clock=lambda: clock[0])
        beat.admitted()
        clock[0] = 0.1
        for line in (beat.tick(), result.stderr):
            assert line and line.startswith("[rustc-heartbeat]"), "shared prefix"
            assert "shared_probe" in line and "still compiling" in line, "active crate"
