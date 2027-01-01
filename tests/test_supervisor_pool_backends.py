"""Check Supervisor health with LocalPool and TokenPool adapters."""

import collections.abc as cabc
import contextlib
import errno
import os
import selectors
import typing as typ
from pathlib import Path

from buildlimits.config import SupervisorConfig
from buildlimits.local_pool import LocalPool
from buildlimits.pool import TokenPool
from buildlimits.supervisor import Supervisor

if typ.TYPE_CHECKING:
    import pytest


@contextlib.contextmanager
def _supervisor_with_pool(
    pool: LocalPool | TokenPool, backend: str
) -> cabc.Generator[Supervisor]:
    """Own a direct-cache supervisor and its concrete pool adapter together."""
    supervisor = Supervisor(
        SupervisorConfig(cache_mode="direct", pool_backend=backend),
        clock=lambda: 0.0,
    )
    supervisor.pool = pool
    try:
        yield supervisor
    finally:
        supervisor.close()


def _assert_unhealthy_and_not_ready(supervisor: Supervisor) -> None:
    """Read the same health and readiness fields exposed to status clients."""
    report = supervisor.status()
    admission = report["admission"]
    assert report["healthy"] is False, "the pool fault changes supervisor health"
    assert isinstance(admission, dict), "admission readiness is structured"
    assert admission["state"] == "unhealthy", "readiness names the unhealthy state"
    assert admission["ready"] is False, "an unhealthy supervisor is not ready"


def _check_read_fault(supervisor: Supervisor) -> None:
    """Let the pool event alone drive the supervisor to an unhealthy exit."""
    supervisor._next_server_poll = float("inf")
    supervisor._next_health_poll = float("inf")
    supervisor._next_cache_poll = float("inf")
    assert supervisor.serve() == 1, "the failed read exits unhealthy"
    _assert_unhealthy_and_not_ready(supervisor)


def _check_identity_fault(supervisor: Supervisor) -> None:
    """Isolate one health poll after the original pool identity is lost."""
    supervisor._next_server_poll = float("inf")
    supervisor._next_health_poll = 0.0
    supervisor._next_cache_poll = float("inf")
    supervisor._tick()
    _assert_unhealthy_and_not_ready(supervisor)


def test_local_pipe_read_failure_reaches_supervisor_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken local wake pipe is drained through the supervisor failure path."""
    pool = LocalPool(1)
    with _supervisor_with_pool(pool, "local") as supervisor:
        supervisor.selector.register(pool.wake_fd, selectors.EVENT_READ, "pool")
        pool.request()
        read = os.read

        def fail_pool_read(fd: int, size: int) -> bytes:
            """Fail only the pool's wake descriptor."""
            if fd == pool.wake_fd:
                raise OSError(errno.EIO, "injected local wake-pipe failure")
            return read(fd, size)

        monkeypatch.setattr(os, "read", fail_pool_read)
        _check_read_fault(supervisor)


def test_guildmaster_eof_reaches_supervisor_readiness(tmp_path: Path) -> None:
    """An empty device double reports its read failure through pool events."""
    device = tmp_path / "guild"
    device.touch()
    pool = TokenPool(device)
    with _supervisor_with_pool(pool, "guildmaster") as supervisor:
        supervisor.selector.register(pool.wake_fd, selectors.EVENT_READ, "pool")
        pool.request()
        _check_read_fault(supervisor)


def test_local_return_failure_reaches_supervisor_readiness() -> None:
    """A rejected local grant return closes admission and readiness."""
    pool = LocalPool(1)
    with _supervisor_with_pool(pool, "local") as supervisor:
        supervisor._return_token(b"foreign")
        _assert_unhealthy_and_not_ready(supervisor)


def test_guildmaster_return_failure_reaches_supervisor_readiness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed device write is handled by the supervisor return boundary."""
    device = tmp_path / "guild"
    os.mkfifo(device)
    pool = TokenPool(device)
    with _supervisor_with_pool(pool, "guildmaster") as supervisor:
        write = os.write

        def fail_pool_write(fd: int, data: bytes) -> int:
            """Fail only writes to the token-device double."""
            if fd == pool.fd:
                raise OSError(errno.EIO, "injected token-device write failure")
            return write(fd, data)

        monkeypatch.setattr(os, "write", fail_pool_write)
        supervisor._return_token(b"+")
        _assert_unhealthy_and_not_ready(supervisor)


def test_local_pool_identity_loss_reaches_supervisor_readiness() -> None:
    """Closing a local pool is observed on the supervisor health poll."""
    pool = LocalPool(1)
    with _supervisor_with_pool(pool, "local") as supervisor:
        pool.close()
        _check_identity_fault(supervisor)
        reason = str(supervisor.status()["health_reason"])
        assert reason == "the local pool budget is no longer usable", reason


def test_replaced_guildmaster_device_reaches_supervisor_readiness(
    tmp_path: Path,
) -> None:
    """A replacement FIFO is detected as loss of the original pool identity."""
    device = tmp_path / "guild"
    os.mkfifo(device)
    pool = TokenPool(device)
    with _supervisor_with_pool(pool, "guildmaster") as supervisor:
        device.unlink()
        os.mkfifo(device)
        _check_identity_fault(supervisor)
