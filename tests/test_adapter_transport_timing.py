"""Keep reply transport independent of stderr and admission presentation.

Clock and deadline callbacks bound socket waits without a pulse dependency. These tests use framed replies and
explicit clock readings so no progress writer or admission state is necessary.
"""

import socket
import time
from threading import Event, Thread

import pytest

from buildlimits import adapter_replies
from buildlimits.adapter_connection import AdapterError, ReplyTiming
from buildlimits.protocol import Queued, encode_reply


@pytest.mark.parametrize("reader", ["next_reply", "receive_reply"])
@pytest.mark.parametrize("expired", [False, True])
def test_reply_transport_uses_clock_only_timing(
    reader: str,
    *,
    expired: bool,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Both reply readers respect expiry and leave caller diagnostics untouched."""
    timing = ReplyTiming(lambda: 5.0, lambda: 10.0)
    client, peer = socket.socketpair()
    with client, peer:
        peer.sendall(encode_reply(Queued(3)))
        client.settimeout(0.7)
        read = getattr(adapter_replies, reader)
        if expired:
            with pytest.raises(AdapterError, match="deadline"):
                read(client, timing, deadline=4.0)
        else:
            assert read(client, timing, deadline=8.0) == Queued(3), "framed reply"
        assert client.gettimeout() == pytest.approx(0.7), "timeout restored"
    assert capfd.readouterr() == ("", ""), "transport has no diagnostic side effects"


def test_next_reply_caps_poll_at_admission_deadline() -> None:
    """An idle admission poll yields at its deadline before a delayed peer reply."""
    client, peer = socket.socketpair()
    done = Event()

    def delayed_reply() -> None:
        """Bound a broken poll without interrupting the valid deadline path."""
        if not done.wait(1.0):
            peer.sendall(encode_reply(Queued(9)))

    sender = Thread(target=delayed_reply)
    with client, peer:
        sender.start()
        try:
            timing = ReplyTiming(time.monotonic, lambda: 99.0)
            deadline = time.monotonic() + 0.2
            assert (
                adapter_replies.next_reply(client, timing, deadline=deadline) is None
            ), "the admission poll yields without consuming a later frame"
            with pytest.raises(AdapterError, match="deadline"):
                adapter_replies.next_reply(client, timing, deadline=deadline)
        finally:
            done.set()
            sender.join(2)
        assert not sender.is_alive(), "delayed peer completed before teardown"
