"""The loopback registry's ownership of its listening socket.

A ``with`` statement never calls ``__exit__`` when ``__enter__`` raises, so a
registry that binds its port and then fails has to release the port itself.
These tests make each later step of the entry fail and then bind the port.
"""

import contextlib
import http.client
import http.server
import socket
import threading
import time
import typing as typ
from unittest import mock

import pytest
from package_cache_registry import LoopbackRegistry, QuietHandler

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from _pytest.monkeypatch import MonkeyPatch

LOOPBACK = "127.0.0.1"


@pytest.fixture
def bound_ports(monkeypatch: MonkeyPatch) -> list[int]:
    """Record every port a registry binds, including by one that fails later.

    The servers are kept alive with their ports, so a listener that nobody
    closed stays open for the test to find instead of being collected.

    Returns
    -------
    list[int]
        The bound ports, in order.
    """
    ports: list[int] = []
    servers: list[http.server.ThreadingHTTPServer] = []

    def bind(
        address: tuple[str, int],
        handler: cabc.Callable[..., http.server.BaseHTTPRequestHandler],
        serve: cabc.Callable[..., http.server.ThreadingHTTPServer] = (
            http.server.ThreadingHTTPServer
        ),
    ) -> http.server.ThreadingHTTPServer:
        """Bind a real listener and record its port."""
        server = serve(address, handler)
        servers.append(server)
        ports.append(int(server.server_address[1]))
        return server

    monkeypatch.setattr(http.server, "ThreadingHTTPServer", bind)
    return ports


def _assert_released(port: int) -> None:
    """Bind ``port``, which fails while any listener still holds it.

    ``SO_REUSEADDR`` ignores a finished connection's lingering state but, on
    Linux, still refuses a port that another socket is listening on.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind((LOOPBACK, port))


def _block_the_tree(root: Path, patched: MonkeyPatch) -> type[Exception]:
    """Put a file where the registry needs a directory.

    Returns
    -------
    type[Exception]
        The error the entry then raises.
    """
    del patched
    (root / "crates").write_text("not a directory")
    return FileExistsError


def _refuse_threads(root: Path, patched: MonkeyPatch) -> type[Exception]:
    """Fail each thread start as the interpreter does when threads run out.

    Returns
    -------
    type[Exception]
        The error the entry then raises.
    """
    del root
    error = RuntimeError("can't start new thread")
    patched.setattr(threading.Thread, "start", mock.Mock(side_effect=error))
    return RuntimeError


@pytest.mark.parametrize(
    "sabotage",
    [
        pytest.param(_block_the_tree, id="registry-write"),
        pytest.param(_refuse_threads, id="thread-start"),
    ],
)
def test_a_failed_entry_releases_the_port(
    tmp_path: Path,
    bound_ports: list[int],
    monkeypatch: MonkeyPatch,
    sabotage: cabc.Callable[[Path, MonkeyPatch], type[Exception]],
) -> None:
    """An entry that fails after binding leaves no listener behind."""
    registry = LoopbackRegistry(tmp_path)

    with monkeypatch.context() as patched:
        error = sabotage(tmp_path, patched)
        with pytest.raises(error), registry:
            pass

    assert len(bound_ports) == 1, "the step failed after the port was bound"
    _assert_released(bound_ports[0])
    assert registry.port == 0, "a registry that never served names no port"


def test_exit_waits_for_a_request_still_closing(tmp_path: Path) -> None:
    """A request thread has released its socket when the ``with`` block ends."""
    closed = threading.Event()

    class SlowToFinish(QuietHandler):
        """Hold the connection open past the serving loop's exit."""

        @typ.override
        def finish(self) -> None:
            """Delay the close, then record that it happened."""
            # Longer than the serving loop's 0.5 s poll, which ``shutdown``
            # waits out.
            time.sleep(1)
            super().finish()
            closed.set()

    with LoopbackRegistry(tmp_path / "registry", SlowToFinish) as registry:
        client = http.client.HTTPConnection(LOOPBACK, registry.port, timeout=10)
        with contextlib.closing(client):
            client.request("GET", "/index/config.json")
            client.getresponse().read()

    assert closed.is_set(), "the exit returned while a request was still open"


def test_a_silent_client_cannot_hold_the_exit(tmp_path: Path) -> None:
    """The registry closes a connection that never sends a request."""
    with (
        LoopbackRegistry(tmp_path / "registry") as registry,
        socket.create_connection((LOOPBACK, registry.port), timeout=10) as client,
    ):
        assert client.recv(1) == b"", "the registry closes an idle connection"


def test_a_served_registry_releases_the_port_on_exit(
    tmp_path: Path, bound_ports: list[int]
) -> None:
    """The port answers inside the ``with`` block and is free after it."""
    with LoopbackRegistry(tmp_path / "registry") as registry:
        assert [registry.port] == bound_ports, "the registry names the bound port"
        with socket.create_connection((LOOPBACK, registry.port), timeout=10):
            pass
        with pytest.raises(OSError, match="in use"):
            _assert_released(registry.port)

    _assert_released(bound_ports[0])
