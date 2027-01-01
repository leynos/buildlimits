"""Check received custody rights across requester validation and placement.

Drive requesters and request_validation to verify compiler-target and control
descriptor separation, ownership transfer, rejection cleanup and validation
refusals. The contracts ensure placement never treats custody as an inherited
compiler target or closes a descriptor owned by another request.
"""

import dataclasses as dc
import errno
import os
import selectors
import socket

import pytest
from descriptor_helpers import open_fds, still_open
from request_helpers import compile_request

from buildlimits import lease_offer, request_validation
from buildlimits.pending_request import Pending
from buildlimits.requesters import Requests


def test_leased_admission_returns_named_control_ownership_without_clearing_input() -> (
    None
):
    """The Pending record owns its control descriptor after recording."""
    with selectors.DefaultSelector() as selector:
        requests = Requests(selector, lambda: 0.0)
        caller, connection = socket.socketpair()
        control, control_peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        control_fd = control.detach()
        received = [control_fd]
        request = dc.replace(compile_request(), leased=True)
        try:
            entry = requests._admit(connection, request, received)
            assert isinstance(entry, Pending), "the request is recorded"
            assert entry.control_fd == control_fd, (
                "the control right has an explicit recorded owner"
            )
            assert entry.fds == [], "the control right is not a compiler target"
            assert received == [control_fd], (
                "the caller's received-rights list stays unchanged"
            )
            requests.forget(entry.request_id)
            assert not still_open([control_fd]), "Pending closes the owned control fd"
        finally:
            requests.close_all()
            caller.close()
            connection.close()
            control_peer.close()
            if still_open([control_fd]):
                os.close(control_fd)


def test_leased_descriptor_count_mismatch_is_a_bad_request() -> None:
    """A leased request needs one received control right beyond its targets."""
    request = dc.replace(compile_request((8,)), leased=True)
    result = request_validation.prepare_compile(
        request,
        received_count=1,
        headroom=request_validation.DescriptorHeadroom(8, 8),
        context=request_validation.CompileContext(0, {"RLIMIT_NOFILE": (64, 128)}),
    )
    assert isinstance(result, request_validation.CompileRefusal), (
        "a mismatched leased request is refused"
    )
    assert result.reason == "bad-request", "the count mismatch is a protocol error"


def test_control_validation_dup_failure_does_not_leak_descriptors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The product validator propagates EMFILE without retaining temporary rights."""
    baseline = open_fds()
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)

    def fail_duplicate(_fd: int) -> int:
        """Model descriptor exhaustion at the product's control inspection."""
        raise OSError(errno.EMFILE, "injected descriptor exhaustion")

    monkeypatch.setattr(lease_offer.os, "dup", fail_duplicate)
    try:
        with pytest.raises(OSError, match="injected descriptor exhaustion") as raised:
            lease_offer.inspect_descriptor_roles((), right.fileno())
        assert raised.value.errno == errno.EMFILE, (
            "the failure is descriptor exhaustion"
        )
    finally:
        left.close()
        right.close()
    assert open_fds() == baseline, "failed validation leaves no temporary descriptor"
