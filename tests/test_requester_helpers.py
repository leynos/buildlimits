"""Shared helpers for requester connection and descriptor tests."""

import contextlib
import os
import selectors
import socket
import typing as typ
from pathlib import Path

import pytest

from buildlimits.journal_priority import Priority
from buildlimits.protocol import Refused, decode_reply, recv_frame, send_frame
from buildlimits.requesters import Requests, listen

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.request_observation import RequestObservation


@pytest.fixture
def listener(tmp_path: Path) -> cabc.Iterator[socket.socket]:
    """Provide the supervisor's listening socket in a private directory.

    Yields
    ------
    socket.socket
        A listener that closes when the fixture ends.
    """
    sock = listen(tmp_path / "run" / "supervisor.sock")
    yield sock
    sock.close()


@contextlib.contextmanager
def request_table(
    observation: RequestObservation | None = None,
) -> cabc.Generator[Requests]:
    """Provide a request table and close its accepted resources on exit.

    Yields
    ------
    Requests
        A request table using one isolated selector and optional observation.
    """
    with selectors.DefaultSelector() as selector:
        requests = Requests(selector, clock=lambda: 0.0, observation=observation)
        try:
            yield requests
        finally:
            requests.close_all()


class DiagnosticRecorder:
    """Keep warning messages and priorities for a requester test."""

    def __init__(self) -> None:
        """Start without diagnostic writes."""
        self.records: list[tuple[str, Priority]] = []

    def __call__(self, message: str, *, priority: Priority) -> None:
        """Record one message and its journal priority."""
        self.records.append((message, priority))

    def only_warning(self) -> str:
        """Return the sole warning text, requiring one WARNING-priority write.

        Returns
        -------
        str
            The recorded warning text.
        """
        assert len(self.records) == 1, "one diagnostic was recorded"
        message, priority = self.records[0]
        assert priority is Priority.WARNING, "the diagnostic keeps warning priority"
        return message


def open_descriptors() -> set[int]:
    """List the descriptors open in this test process.

    Returns
    -------
    set[int]
        Descriptor numbers that are open in the current process.
    """
    return {int(entry.name) for entry in Path("/proc/self/fd").iterdir()}


def send_with_descriptor(listener: socket.socket, frame: bytes) -> socket.socket:
    """Send one request frame with a temporary pipe descriptor.

    Returns
    -------
    socket.socket
        The connected client, which the caller closes after reading the reply.
    """
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(listener.getsockname())
    read_end, write_end = os.pipe()
    send_frame(client, frame, [read_end])
    os.close(read_end)
    os.close(write_end)
    return client


def receive_refusal(
    requests: Requests, listener: socket.socket, client: socket.socket
) -> Refused:
    """Accept one request and decode its refusal response.

    Returns
    -------
    Refused
        The refusal sent to the connected client.
    """
    entry = requests.accept(listener, status=lambda: {"healthy": True})
    assert entry is None, "a refused request is not recorded"
    frame = recv_frame(client)
    assert frame is not None, "the caller receives a refusal"
    response = decode_reply(frame[0])
    assert isinstance(response, Refused), "the caller receives a refusal response"
    return response
