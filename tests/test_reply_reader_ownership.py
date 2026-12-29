"""Incremental reply deadlines retain bytes while closing unsolicited rights."""

import os
import socket
import time
from unittest import mock

import pytest
from descriptor_helpers import open_fds

from buildlimits import adapter_reply_reader
from buildlimits.adapter_connection import (
    AdapterError,
    ReplyTiming,
    SupervisorClosedError,
)
from buildlimits.adapter_reply_reader import ReplyReader
from buildlimits.frame_payload import MAX_FRAME_BYTES
from buildlimits.framing import DescriptorTruncationError
from buildlimits.protocol import ProtocolError, Queued, decode_reply, encode_reply


@pytest.mark.parametrize("cut", [2, 8])
def test_partial_reply_yields_then_preserves_bytes_and_closes_rights(cut: int) -> None:
    """Observation deadlines retain framing state without retaining SCM_RIGHTS."""
    read_fd, write_fd = os.pipe()
    client, peer = socket.socketpair()
    try:
        with client, peer:
            client.settimeout(0.7)
            baseline = open_fds()
            reader = ReplyReader()
            frame = encode_reply(Queued(3))
            timing = ReplyTiming(time.monotonic, lambda: 0.02)
            socket.send_fds(peer, [frame[:cut]], [read_fd])
            assert reader.read(client, timing, None) is None, "partial reply yields"
            assert open_fds() == baseline, "stray rights close before the yield"
            assert client.gettimeout() == pytest.approx(0.7), (
                "observation yield restores timeout"
            )
            peer.sendall(frame[cut:] + encode_reply(Queued(4)))
            first = reader.read(client, timing, None)
            assert first is not None and decode_reply(first) == Queued(3), (
                "the full partial frame is preserved"
            )
            second = reader.read(client, timing, None)
            assert second is not None and decode_reply(second) == Queued(4), (
                "the reader does not consume bytes belonging to the next frame"
            )
            assert open_fds() == baseline, "completed replies retain no rights"
    finally:
        os.close(read_fd)
        os.close(write_fd)


@pytest.mark.parametrize("cut", [0, 2, 8])
def test_reply_reader_eof_preserves_lost_supervisor_semantics(cut: int) -> None:
    """Boundary and partial EOF both report supervisor loss to the adapter."""
    client, peer = socket.socketpair()
    with client, peer:
        frame = encode_reply(Queued(3))
        if cut:
            peer.sendall(frame[:cut])
        peer.shutdown(socket.SHUT_WR)
        with pytest.raises(SupervisorClosedError):
            ReplyReader().read(client, ReplyTiming(time.monotonic, lambda: 1), None)


def test_partial_reply_cannot_extend_admission_deadline() -> None:
    """An incomplete header respects the original admission time budget."""
    client, peer = socket.socketpair()
    with client, peer:
        peer.sendall(encode_reply(Queued(1))[:2])
        timing = ReplyTiming(time.monotonic, lambda: 1.0)
        with pytest.raises(AdapterError, match="deadline expired"):
            ReplyReader().read(client, timing, time.monotonic() + 0.02)


def test_interrupt_restores_timeout_without_retaining_rights(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling a partial receipt leaves no descriptor or socket-mode changes."""
    client, peer = socket.socketpair()
    with client, peer:
        client.settimeout(0.7)
        reader = ReplyReader()
        timing = ReplyTiming(time.monotonic, lambda: 0.02)
        peer.sendall(encode_reply(Queued(2))[:2])
        assert reader.read(client, timing, None) is None, "partial state established"
        baseline = open_fds()
        poll = mock.Mock(side_effect=KeyboardInterrupt)
        monkeypatch.setattr(adapter_reply_reader.select, "select", poll)
        with pytest.raises(KeyboardInterrupt):
            reader.read(client, timing, None)
        poll.assert_called_once()
        assert client.gettimeout() == pytest.approx(0.7), (
            "first interrupt restores original timeout without retry"
        )
        assert open_fds() == baseline, "cancellation leaves no owned rights"


def test_oversized_partial_header_is_rejected_before_body_receipt() -> None:
    """The incremental path reuses the established frame length ceiling."""
    client, peer = socket.socketpair()
    with client, peer:
        peer.sendall((MAX_FRAME_BYTES + 1).to_bytes(4, "big"))
        with pytest.raises(ProtocolError, match="exceeds"):
            ReplyReader().read(client, ReplyTiming(time.monotonic, lambda: 1), None)


@pytest.mark.parametrize("timeout", [0.0, -1.0])
def test_readable_complete_reply_wins_over_expired_observation(timeout: float) -> None:
    """A due observation cannot starve a complete already-readable reply."""
    client, peer = socket.socketpair()
    with client, peer:
        peer.sendall(encode_reply(Queued(5)))
        reader = ReplyReader()
        timing = ReplyTiming(time.monotonic, lambda: timeout)
        body = None
        for _attempt in range(3):
            body = reader.read(client, timing, None)
            if body is not None:
                break
        assert body is not None and decode_reply(body) == Queued(5), (
            "bounded polls preserve readable data even when the observation is due"
        )


def test_truncated_rights_are_rejected_without_leaking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The incremental receipt rejects native ancillary truncation safely."""
    client, peer = socket.socketpair()
    with client, peer:
        baseline = open_fds()
        monkeypatch.setattr(adapter_reply_reader, "MAX_FDS", 0)
        socket.send_fds(peer, [encode_reply(Queued(1))[:2]], [peer.fileno()])
        with pytest.raises(DescriptorTruncationError):
            ReplyReader().read(client, ReplyTiming(time.monotonic, lambda: 1), None)
        assert open_fds() == baseline, "discarded ancillary rights leave no live copy"


def test_incomplete_frame_requests_a_wait_instead_of_spinning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A consumed partial header is followed by a positive bounded poll."""
    client, peer = socket.socketpair()
    with client, peer:
        peer.sendall(encode_reply(Queued(1))[:2])
        poll = mock.Mock(side_effect=[([client], [], []), ([], [], [])])
        monkeypatch.setattr(adapter_reply_reader.select, "select", poll)
        timing = ReplyTiming(lambda: 0.0, lambda: 0.1)
        assert ReplyReader().read(client, timing, None) is None, "incomplete frame"
        assert poll.call_count == 2, "one readable poll and one pending wait"
        assert all(call.args[3] > 0 for call in poll.call_args_list), (
            "the partial read does not request a zero-timeout busy loop"
        )
