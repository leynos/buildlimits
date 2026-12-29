"""Keep reply transport independent of stderr and admission presentation.

Clock and deadline callbacks bound socket waits. The explicit pulse callback
is unused during reply reads. These tests use framed replies and
explicit clock readings so no progress writer or admission state is necessary.
"""

import socket
from unittest import mock

import pytest

from buildlimits import adapter_replies
from buildlimits.adapter_connection import AdapterError, WaitTiming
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
    timing = WaitTiming(lambda: 5.0, lambda: 10.0, lambda: None)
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


def test_next_reply_caps_poll_at_admission_deadline(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """A distant pulse deadline cannot extend the admission timeout."""
    poll = mock.Mock(return_value=([], [], []))
    monkeypatch.setattr(adapter_replies.select, "select", poll)
    client, peer = socket.socketpair()
    with client, peer:
        timing = WaitTiming(lambda: 7.0, lambda: 99.0, lambda: None)
        assert adapter_replies.next_reply(client, timing, deadline=9.0) is None, (
            "no reply"
        )
        poll.assert_called_once_with([client], [], [], 2.0)
    assert capfd.readouterr() == ("", ""), "polling emits no progress"
