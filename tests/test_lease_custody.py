"""Probe RFC 0004's hold-only handoff independently of any admission token."""

import contextlib
import errno
import fcntl
import os
import socket
import tempfile
import typing as typ
from pathlib import Path

import pytest
from descriptor_helpers import open_fds
from hypothesis import given, settings
from hypothesis import strategies as st

from buildlimits.adapter_connection import AdapterError
from buildlimits.adapter_invocation import dispatch_admitted
from buildlimits.descriptors import close_all
from buildlimits.lease_custody import (
    CONTROL,
    LEASES,
    CustodyRefusal,
    arm_custody,
    mark_handoff_close_on_exec,
    parse_handoff,
)
from buildlimits.lease_fds import LEASE_FDS_VARIABLE
from buildlimits.lease_offer import inspect_descriptor_roles
from buildlimits.protocol import encode_frame, recv_frame, send_frame

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@contextlib.contextmanager
def _regular_lease_offer(
    tmp_path: Path, *, control_type: int = socket.SOCK_SEQPACKET
) -> cabc.Generator[tuple[Path, typ.BinaryIO, socket.socket, socket.socket]]:
    """Open a regular lock and control pair for role validation.

    Example
    -------
    The alias test opens the yielded path a second time to compare identities.
    """
    path = tmp_path / "lease"
    path.touch()
    control, producer = socket.socketpair(type=control_type)
    with path.open("rb") as lease, control, producer:
        yield path, lease, control, producer


def _assert_roles_rejected(locks: tuple[int, ...], control: int) -> None:
    """Require the role validator to refuse this descriptor combination."""
    with pytest.raises(ValueError, match=r"^$"):
        inspect_descriptor_roles(locks, control)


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


def test_offer_parse_is_read_only_until_inheritance_is_marked(
    tmp_path: Path,
) -> None:
    """Validation preserves the mapping and flags until the explicit marking step."""
    adapter, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with adapter, producer, (tmp_path / "lock").open("wb") as lease:
        for fd in (adapter.fileno(), producer.fileno(), lease.fileno()):
            os.set_inheritable(fd, True)
        env = {CONTROL: f"v1:{adapter.fileno()}", LEASES: f"v1:{lease.fileno()}"}
        handoff = parse_handoff(env)
        assert handoff is not None, "one typed hold-only handoff is returned"
        assert handoff.control == adapter.fileno(), "the control role is explicit"
        assert handoff.locks == (lease.fileno(),), "lock roles stay separate"
        assert env == {
            CONTROL: f"v1:{adapter.fileno()}",
            LEASES: f"v1:{lease.fileno()}",
        }, "parsing does not mutate the caller's mapping"
        assert adapter.get_inheritable(), "parsing does not change control flags"
        assert os.get_inheritable(lease.fileno()), "parsing does not change lock flags"

        mark_handoff_close_on_exec(handoff)

        assert not adapter.get_inheritable(), "control channel is private"
        assert not os.get_inheritable(lease.fileno()), "no lock leaks"
        assert producer.get_inheritable(), "unrelated flags survive"
        assert env[CONTROL] == f"v1:{adapter.fileno()}", (
            "the adapter entry point owns environment removal"
        )


def test_lock_offer_rejects_a_non_regular_descriptor() -> None:
    """A socket cannot take the role of an already locked regular file."""
    lock, unrelated = socket.socketpair(type=socket.SOCK_SEQPACKET)
    control, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with lock, unrelated, control, producer:
        with pytest.raises(ValueError, match=r"^$"):
            inspect_descriptor_roles((lock.fileno(),), control.fileno())


def test_lock_offer_rejects_two_descriptors_for_one_inode(tmp_path: Path) -> None:
    """Two names for one file do not count as distinct lease locks."""
    with _regular_lease_offer(tmp_path) as (path, first, control, _producer):
        with path.open("rb") as duplicate:
            _assert_roles_rejected(
                (first.fileno(), duplicate.fileno()), control.fileno()
            )


def test_control_offer_rejects_a_stream_socket(tmp_path: Path) -> None:
    """The control role requires a connected Unix sequenced-packet socket."""
    with _regular_lease_offer(tmp_path, control_type=socket.SOCK_STREAM) as (
        _path,
        lease,
        control,
        _producer,
    ):
        _assert_roles_rejected((lease.fileno(),), control.fileno())


def test_offer_rejects_mixed_legacy_variables_without_changing_flags(
    tmp_path: Path,
) -> None:
    """A mixed handoff fails before either offered descriptor changes flags."""
    with _regular_lease_offer(tmp_path) as (_path, lease, control, _producer):
        for fd in (control.fileno(), lease.fileno()):
            os.set_inheritable(fd, True)
        env = {
            CONTROL: f"v1:{control.fileno()}",
            LEASES: f"v1:{lease.fileno()}",
            LEASE_FDS_VARIABLE: "3",
        }

        with pytest.raises(ValueError, match=r"^$"):
            parse_handoff(env)

        assert control.get_inheritable(), "the control right was not changed"
        assert os.get_inheritable(lease.fileno()), "the lock right was not changed"


@pytest.mark.parametrize("missing", [LEASES, CONTROL], ids=["locks", "control"])
def test_offer_requires_both_roles(missing: str, tmp_path: Path) -> None:
    """An incomplete environment never starts a strict launch."""
    with _regular_lease_offer(tmp_path) as (_path, lease, control, _producer):
        env = {
            CONTROL: f"v1:{control.fileno()}",
            LEASES: f"v1:{lease.fileno()}",
        }
        del env[missing]

        with pytest.raises(ValueError, match=r"^$"):
            parse_handoff(env)


@pytest.mark.parametrize(
    ("scope_exists", "expected"),
    [
        (False, CustodyRefusal.UNAVAILABLE),
        (True, CustodyRefusal.TIMED_OUT),
    ],
    ids=["scope-unavailable", "acknowledgement-timeout"],
)
def test_custody_failures_return_bounded_reasons(
    tmp_path: Path,
    scope_exists: bool,
    expected: CustodyRefusal,
) -> None:
    """An unavailable scope or missing arm reply produces a bounded refusal."""
    scope = tmp_path / "scope"
    if scope_exists:
        scope.mkdir()
        (scope / "cgroup.events").write_bytes(b"populated 1\n")
    control, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with control, producer:
        assert arm_custody(scope, control.fileno(), ack_seconds=0.001) is expected, (
            "custody failures do not expose raw operating-system errors"
        )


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
            parse_handoff(env)
        assert adapter.get_inheritable(), "validation precedes changes"


@pytest.mark.parametrize("reply", [b"armed", b"refused", b"armed!"])
def test_custodian_receives_the_placed_scope(tmp_path: Path, reply: bytes) -> None:
    """Only an exact acknowledgement permits compiler execution."""
    events = tmp_path / "cgroup.events"
    events.write_bytes(b"populated 1\n")
    adapter, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with adapter, producer:
        producer.sendall(reply)
        result = arm_custody(tmp_path, adapter.fileno())
        assert (result is None) == (reply == b"armed"), "only armed permits launch"
        if reply != b"armed":
            assert result is CustodyRefusal.REFUSED, "unexpected replies are bounded"
        packet, rights, _, _ = socket.recv_fds(producer, 4, 1, socket.MSG_CMSG_CLOEXEC)
        try:
            assert packet == b"arm", "bounded request to arm protection"
            (held,) = rights
            assert os.path.samestat(os.fstat(held), events.stat()), "scope identity"
        finally:
            close_all(rights)


def test_descriptor_role_inspection_preserves_flags_and_descriptors(
    tmp_path: Path,
) -> None:
    """Kernel role inspection closes its duplicate and leaves flags untouched."""
    with _regular_lease_offer(tmp_path) as (_path, lease, control, _producer):
        os.set_inheritable(lease.fileno(), True)
        os.set_inheritable(control.fileno(), True)
        before = open_fds()
        inspect_descriptor_roles((lease.fileno(),), control.fileno())
        assert open_fds() == before, "inspection leaves no duplicate descriptor"
        assert os.get_inheritable(lease.fileno()), "lock inheritance is unchanged"
        assert control.get_inheritable(), "control inheritance is unchanged"


def _duplicate_for_offer(
    stack: contextlib.ExitStack,
    lock_fds: list[int],
    indices: list[int],
) -> tuple[int, ...]:
    """Duplicate selected locks and register each right with its owner.

    Examples
    --------
    A stack closes every returned descriptor when its scope exits, including
    descriptors allocated before a later duplication failure.
    """
    offered = []
    for index in indices:
        fd = os.dup(lock_fds[index])
        stack.callback(os.close, fd)
        offered.append(fd)
    return tuple(offered)


def test_partial_offer_duplication_closes_rights_after_emfile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Earlier duplicates close when a later allocation exhausts descriptors."""
    with contextlib.ExitStack() as owner:
        lock_fds = [
            owner.enter_context(tempfile.TemporaryFile()).fileno() for _ in range(2)
        ]
        real_dup = os.dup
        duplicated: list[int] = []
        calls = 0

        def fail_after_one(fd: int) -> int:
            """Allocate once, then model the kernel's descriptor limit."""
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError(errno.EMFILE, "simulated descriptor exhaustion")
            duplicate = real_dup(fd)
            duplicated.append(duplicate)
            return duplicate

        monkeypatch.setattr(os, "dup", fail_after_one)
        with pytest.raises(OSError, match="simulated descriptor exhaustion") as raised:
            with contextlib.ExitStack() as offered_owner:
                _duplicate_for_offer(offered_owner, lock_fds, [0, 1])

        assert raised.value.errno == errno.EMFILE, "the second allocation is refused"
        assert calls == 2, "the test reaches a partial allocation failure"
        leaked = set(duplicated).intersection(open_fds())
        for fd in leaked:
            os.close(fd)
        assert not leaked, "the first descriptor is closed by its owning stack"


@given(
    indices=st.lists(st.integers(min_value=0, max_value=15), min_size=1, max_size=16)
)
@settings(max_examples=40, deadline=None, database=None)
def test_descriptor_role_inspection_accepts_distinct_files_and_rejects_aliases(
    indices: list[int],
) -> None:
    """Generated descriptor lists preserve one-inode-per-lock ownership."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        paths = [root / f"lease-{index}" for index in range(16)]
        for path in paths:
            path.touch()

        with contextlib.ExitStack() as stack:
            lock_fds = [stack.enter_context(path.open("rb")).fileno() for path in paths]
            control, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
            stack.enter_context(control)
            stack.enter_context(producer)
            offered = _duplicate_for_offer(stack, lock_fds, indices)

            if len(set(indices)) == len(indices):
                inspect_descriptor_roles(offered, control.fileno())
            else:
                with pytest.raises(ValueError, match=r"^$"):
                    inspect_descriptor_roles(offered, control.fileno())


def test_nested_strict_offer_never_executes() -> None:
    """An existing admission cannot cover a fresh custody offer."""
    with socket.socket() as control, pytest.raises(AdapterError, match="nested lease"):
        dispatch_admitted(["/nonexistent"], {}, control.fileno())
