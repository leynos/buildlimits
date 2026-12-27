"""Probe RFC 0004's hold-only handoff independently of any admission token."""

import contextlib
import fcntl
import os
import socket
import typing as typ

import pytest

from buildlimits.adapter_connection import AdapterError
from buildlimits.adapter_invocation import dispatch_admitted
from buildlimits.descriptors import close_all
from buildlimits.lease_custody import CONTROL, LEASES, confirm_custody, take_control
from buildlimits.protocol import encode_frame, recv_frame, send_frame

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path


@contextlib.contextmanager
def _transfer(source: int) -> cabc.Generator[int]:
    """Transfer one open file description over the existing admission transport."""
    sender, recipient = socket.socketpair()
    with sender, recipient:
        send_frame(sender, encode_frame({"hold_count": 1}), [source])
        receipt = recv_frame(recipient)
        assert receipt is not None, "the receiver must own the right before acceptance"
        _, rights = receipt
        try:
            (held,) = rights
            assert not os.get_inheritable(held), "the lease must close on exec"
            yield held
        finally:
            close_all(rights)


@pytest.mark.parametrize(
    "has_custodian", [False, True], ids=["supervisor-only", "custody"]
)
def test_last_holder_controls_cleanup_after_supervisor_loss(
    tmp_path: Path, *, has_custodian: bool
) -> None:
    """Compare a supervisor-only handoff with an independent surviving copy.

    Closing all copies in one role models its death. An independently opened
    descriptor probes whether a cleaner could reclaim the tree at that point.
    """
    path = tmp_path / "lease"
    path.touch()
    exclusive = fcntl.LOCK_EX | fcntl.LOCK_NB
    with path.open("rb") as cleaner, contextlib.ExitStack() as custody:
        with contextlib.ExitStack() as supervisor:
            with path.open("rb") as launcher:
                fcntl.flock(launcher, fcntl.LOCK_SH)
                queued = supervisor.enter_context(_transfer(launcher.fileno()))
            with pytest.raises(BlockingIOError):
                fcntl.flock(cleaner, exclusive)
            if has_custodian:
                custody.enter_context(_transfer(queued))
        if has_custodian:
            with pytest.raises(BlockingIOError):
                fcntl.flock(cleaner, exclusive)
        else:
            fcntl.flock(cleaner, exclusive)
            fcntl.flock(cleaner, fcntl.LOCK_UN)
    with path.open("rb") as released:
        fcntl.flock(released, exclusive)


def test_offer_preserves_other_rights_and_strips_handoff(tmp_path: Path) -> None:
    """Only the offered lock and control socket leave the compiler target set."""
    adapter, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with adapter, producer, (tmp_path / "lock").open("wb") as lease:
        for fd in (adapter.fileno(), producer.fileno(), lease.fileno()):
            os.set_inheritable(fd, True)
        env = {CONTROL: f"v1:{adapter.fileno()}", LEASES: f"v1:{lease.fileno()}"}
        assert take_control(env) == adapter.fileno(), "one hold-only control right"
        assert not env, "nested adapters must never see stale numbers"
        assert not adapter.get_inheritable(), "control channel is private"
        assert not os.get_inheritable(lease.fileno()), "no lock leaks"
        assert producer.get_inheritable(), "unrelated flags survive"


@pytest.mark.parametrize(
    "offer",
    ["v1:0", "v2:3", "v1:03", "v1:3,3", "v1:99999999", "v1:" + ",".join(["5"] * 17)],
)
def test_bad_offer_changes_no_flags(offer: str) -> None:
    """An invalid offer must fail before changing an unrelated descriptor."""
    adapter, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with adapter, producer:
        adapter.set_inheritable(True)
        env = {CONTROL: f"v1:{adapter.fileno()}", LEASES: offer}
        with pytest.raises((ValueError, OSError)):
            take_control(env)
        assert adapter.get_inheritable(), "validation precedes changes"


@pytest.mark.parametrize("reply", [b"armed", b"refused", b"armed!"])
def test_custodian_receives_the_placed_scope(tmp_path: Path, reply: bytes) -> None:
    """Only an exact acknowledgement permits compiler execution."""
    events = tmp_path / "cgroup.events"
    events.write_bytes(b"populated 1\n")
    adapter, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with adapter, producer:
        producer.sendall(reply)
        result = confirm_custody(tmp_path, adapter.fileno())
        assert (result is None) == (reply == b"armed"), "only armed permits launch"
        packet, rights, _, _ = socket.recv_fds(producer, 4, 1, socket.MSG_CMSG_CLOEXEC)
        try:
            assert packet == b"arm", "bounded request to arm protection"
            (held,) = rights
            assert os.path.samestat(os.fstat(held), events.stat()), "scope identity"
        finally:
            close_all(rights)


def test_nested_strict_offer_never_executes() -> None:
    """An existing admission cannot cover a fresh custody offer."""
    with socket.socket() as control, pytest.raises(AdapterError, match="nested lease"):
        dispatch_admitted(["/nonexistent"], {}, control.fileno())
