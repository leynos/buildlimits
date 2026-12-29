"""Probe RFC 0004 hold-only rights independently of admission tokens.

Exercise descriptor syntax, kernel roles, inode aliasing, mixed legacy offers,
close-on-exec ownership and custodian arming. lease_offer reads typed offers,
adapter_invocation marks accepted rights and lease_custody selects placement
policy before lease_custody_transport transfers the scope.
"""

import contextlib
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

from buildlimits import adapter_invocation, lease_offer
from buildlimits.adapter_connection import AdapterError
from buildlimits.adapter_invocation import dispatch_admitted
from buildlimits.descriptors import close_all
from buildlimits.lease_custody import CustodyRefusal
from buildlimits.lease_custody_transport import arm_custody
from buildlimits.lease_fds import LEASE_FDS_VARIABLE
from buildlimits.lease_offer import CONTROL, LEASES, inspect_descriptor_roles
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
    "has_independent_copy", [False, True], ids=["supervisor-only", "independent-copy"]
)
def test_kernel_flock_probe_last_holder_controls_cleanup_after_supervisor_loss(
    tmp_path: Path, *, has_independent_copy: bool
) -> None:
    """Probe kernel flock release with and without an independent descriptor copy.

    This test exercises Linux open-file-description behaviour only. Product
    ``arm_custody`` tests cover the transport's scope-descriptor handoff.
    """
    path = tmp_path / "lease"
    path.touch()
    exclusive = fcntl.LOCK_EX | fcntl.LOCK_NB
    with path.open("rb") as cleaner, contextlib.ExitStack() as retained_copy:
        with contextlib.ExitStack() as supervisor:
            with path.open("rb") as launcher:
                fcntl.flock(launcher, fcntl.LOCK_SH)
                queued = supervisor.enter_context(_transfer(launcher.fileno()))
            with pytest.raises(BlockingIOError):
                fcntl.flock(cleaner, exclusive)
            if has_independent_copy:
                retained_copy.enter_context(_transfer(queued))
        if has_independent_copy:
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
        handoff = lease_offer.read_handoff(env)
        assert handoff is not None, "one typed hold-only handoff is returned"
        assert handoff.control == adapter.fileno(), "the control role is explicit"
        assert handoff.locks == (lease.fileno(),), "lock roles stay separate"
        assert env == {
            CONTROL: f"v1:{adapter.fileno()}",
            LEASES: f"v1:{lease.fileno()}",
        }, "parsing does not mutate the caller's mapping"
        assert adapter.get_inheritable(), "parsing does not change control flags"
        assert os.get_inheritable(lease.fileno()), "parsing does not change lock flags"

        adapter_invocation.mark_handoff_close_on_exec(handoff)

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
            lease_offer.read_handoff(env)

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
            lease_offer.read_handoff(env)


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
    "case",
    [
        pytest.param("control-role", id="control-as-lock"),
        pytest.param("version", id="unknown-version"),
        pytest.param("leading-zero", id="leading-zero"),
        pytest.param("alias", id="duplicate-lock"),
        pytest.param("unavailable", id="unavailable-lock"),
        pytest.param("over-budget", id="over-budget"),
    ],
)
def test_bad_offer_changes_no_flags(case: str, tmp_path: Path) -> None:
    """Every offered lock and control flag stays unchanged after rejection."""
    with contextlib.ExitStack() as owner:
        lock_fds = []
        for index in range(3):
            path = tmp_path / f"lease-{index}"
            path.touch()
            lock_fd = os.open(path, os.O_RDONLY)
            owner.callback(os.close, lock_fd)
            lock_fds.append(lock_fd)
        adapter, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
        owner.enter_context(adapter)
        owner.enter_context(producer)

        lock_offer = ",".join(map(str, lock_fds))
        offers = {
            "control-role": f"v1:{adapter.fileno()},{lock_offer}",
            "version": f"v2:{lock_offer}",
            "leading-zero": f"v1:0{lock_fds[0]},{lock_fds[1]},{lock_fds[2]}",
            "alias": f"v1:{lock_fds[0]},{lock_fds[0]},{lock_fds[1]},{lock_fds[2]}",
            "unavailable": f"v1:99999999,{lock_offer}",
            "over-budget": "v1:" + ",".join(str(lock_fds[i % 3]) for i in range(17)),
        }
        inspected_fds = (*lock_fds, adapter.fileno())
        for fd in inspected_fds:
            os.set_inheritable(fd, True)
        env = {CONTROL: f"v1:{adapter.fileno()}", LEASES: offers[case]}
        with pytest.raises((ValueError, OSError)):
            lease_offer.read_handoff(env)
        assert all(os.get_inheritable(fd) for fd in inspected_fds), (
            "rejection leaves every lease and control flag unchanged"
        )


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
            offered = tuple(lock_fds[index] for index in indices)

            if len(set(indices)) == len(indices):
                inspect_descriptor_roles(offered, control.fileno())
            else:
                with pytest.raises(ValueError, match=r"^$"):
                    inspect_descriptor_roles(offered, control.fileno())


def test_nested_strict_offer_never_executes() -> None:
    """An existing admission cannot cover a fresh custody offer."""
    with socket.socket() as control, pytest.raises(AdapterError, match="nested lease"):
        dispatch_admitted(["/nonexistent"], {}, control.fileno())
