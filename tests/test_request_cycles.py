"""Repeated requester faults distinguish bounded retention from descriptor leaks."""

import contextlib
import dataclasses as dc
import errno
import os
import socket
import threading
import typing as typ
from unittest import mock

import pytest
from broken_stream import broken_stream
from descriptor_helpers import isolated, open_fds
from pool_helpers import FakePool, attach_pool
from request_helpers import compile_request

from buildlimits import cgroups, groups, launch, lease_custody_transport
from buildlimits.admission import CachePermission
from buildlimits.config import SupervisorConfig
from buildlimits.protocol import Queued
from buildlimits.supervisor import Supervisor

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.systemd import UserManager


@dc.dataclass(slots=True)
class _RecordOwner:
    """Share one sink for the bounded records produced by this test."""

    records: list[dict[str, str]]


class _RecordingSpan(_RecordOwner):
    """Capture the bounded attributes that survive a broken error journal."""

    def finish(self, **attributes: str) -> None:
        """Snapshot the terminal placement attributes."""
        self.records.append(dict(attributes))


class _RecordingTracer(_RecordOwner):
    """Supply the one span boundary used by placement failure accounting."""

    def start(self, _operation: str) -> _RecordingSpan:
        """Return a span that records its final bounded attributes."""
        return _RecordingSpan(self.records)


class _ScopeManager:
    """Materialize test scopes so the production custody port can open them."""

    def __init__(self, path: Path) -> None:
        """Remember where transient scope fixtures should be created."""
        self.path = path

    def start_scope(self, unit: str, _pid: int, _slice_unit: str) -> None:
        """Create the event-file boundary used by the real custody operation."""
        scope = self.path / unit
        scope.mkdir(parents=True, exist_ok=True)
        (scope / "cgroup.events").write_bytes(b"populated 1\n")


def _cycle(
    supervisor: Supervisor,
    mode: str,
    *,
    leased: bool = False,
    control_fd: int | None = None,
) -> None:
    """Exercise real recorded sockets through cancellation or failed launch."""
    baseline = open_fds()
    client, server = socket.socketpair()
    source = os.dup(server.fileno() if control_fd is None else control_fd)
    with client, server:
        request = dc.replace(compile_request(() if leased else (8,)), leased=leased)
        entry = supervisor.requests._admit(server, request, [source])
        assert entry is not None, "each cycle begins with recorded ownership"
        if leased:
            assert not entry.fds and entry.control_fd == source, (
                "the control right has a named role outside compiler targets"
            )
            assert supervisor.requests.retained == 2, (
                "the request connection and control right both count as retained"
            )
        supervisor._apply(
            supervisor.admission.submit(entry.request_id, cacheable=False)
        )
        _complete_cycle(supervisor, client, entry.request_id, mode)
        assert (
            not supervisor.requests.pending and not supervisor.requests.failed_replies
        ), "every completed fault ends requester ownership"
        assert (
            not supervisor.admission.queue and supervisor.admission.tokens_held() == 0
        ), "no request or compiler token is stranded"
        assert supervisor.admission.healthy, (
            "requester faults do not damage admission health"
        )
        with pytest.raises(OSError, match="Bad file descriptor") as caught:
            os.fstat(source)
        assert caught.value.errno == errno.EBADF, (
            "the received right closes exactly once"
        )
    assert open_fds() == baseline, "each round recovers its exact descriptor baseline"


def _complete_cycle(
    supervisor: Supervisor, client: socket.socket, request_id: int, mode: str
) -> None:
    """Apply one cycle's completion event after admission records it."""
    if mode in {"spawn", "custody", "release"}:
        supervisor._apply(
            supervisor.admission.token_arrived(
                b"+", cache_permitted=CachePermission.PERMITTED
            )
        )
        return
    client.close()
    if mode == "reply":
        supervisor.requests.notify(request_id, Queued(1))
        supervisor._failed_replies()
        return
    supervisor._connection_ready(request_id)


@contextlib.contextmanager
def _cycle_supervisor(
    path: Path,
) -> cabc.Generator[tuple[Supervisor, FakePool]]:
    """Own one supervisor and its admission pool for a fault-cycle fixture."""
    supervisor = Supervisor(SupervisorConfig(cache_mode="direct"))
    pool = attach_pool(supervisor)
    supervisor.groups.slice_dir = path
    supervisor.groups.manager = typ.cast("UserManager", _ScopeManager(path))
    try:
        yield supervisor, pool
    finally:
        supervisor.requests.close_all()
        supervisor.selector.close()


def _repeated(_report: int, path: Path) -> object:
    """Repeat three ownership outcomes twelve times in one disposable process."""
    baseline = open_fds()
    with _cycle_supervisor(path) as (supervisor, pool):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                launch,
                "spawn_held",
                mock.Mock(
                    side_effect=OSError(errno.EMFILE, "injected launch pressure")
                ),
            )
            patch.setattr(groups, "log", broken_stream().write)
            _cycle(supervisor, "spawn", leased=True)
            for _round in range(12):
                for mode in ("cancel", "reply", "spawn"):
                    _cycle(supervisor, mode)
        supervisor.requests.close_all()
        supervisor.requests.close_all()
        assert not supervisor.selector.get_map(), "shutdown retains no requester watch"
        result = {
            "returned": len(pool.returned),
            "held": supervisor.admission.tokens_held(),
            "retained": supervisor.requests.retained,
        }
    result["baseline"] = open_fds() == baseline
    return result


def test_repeated_cancel_reply_and_spawn_failures_recover(tmp_path: Path) -> None:
    """Ordinary and strict faults restore baselines and return each admitted token once."""
    result = isolated(lambda report: _repeated(report, tmp_path))
    assert isinstance(result, dict), "the child reports fault-cycle evidence"
    assert result["returned"] == 13, "each admitted token returns exactly once"
    assert result["held"] == 0, "no completed compiler retains admission"
    assert result["retained"] == 0, "request ownership is fully reclaimed"
    assert result["baseline"], "all cycles restore the exact descriptor baseline"


def _strict_failures(_report: int, path: Path) -> object:
    """Reject a stream control channel in a real held-child placement."""
    records: list[dict[str, str]] = []
    with _cycle_supervisor(path) as (supervisor, pool):
        supervisor.tracer = typ.cast("typ.Any", _RecordingTracer(records))
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(groups, "log", broken_stream().write)
            patch.setattr(cgroups, "wait_for_membership", lambda *_args: True)
            for mode in ("cancel", "reply", "custody"):
                _cycle(supervisor, mode, leased=True)
            with pytest.MonkeyPatch.context() as release_patch:

                def fail_release(_child: launch.HeldChild) -> None:
                    """Leave the scoped child held when the barrier write fails."""
                    raise OSError(errno.EPIPE, "injected barrier failure")

                release_patch.setattr(launch.HeldChild, "release", fail_release)
                _cycle(supervisor, "release")
            _cycle(supervisor, "custody", leased=True)
        assert not supervisor.groups.running, "no child was released"
        assert not supervisor.requests.retained, "control rights are released"
        categories = [record["failure_category"] for record in records]
        return {"returned": len(pool.returned), "categories": categories}


def test_refusal_and_release_failures_survive_diagnostic_loss(
    tmp_path: Path,
) -> None:
    """Custody and release faults return grants despite an unwritable journal."""
    result = isolated(lambda report: _strict_failures(report, tmp_path))
    assert isinstance(result, dict), "the child returns placement evidence"
    assert result["returned"] == 3, "later requests can use recovered capacity"
    assert "lease_custody_refused" in result["categories"], (
        "the span retains the custody refusal when its journal write fails"
    )
    assert "launch_release" in result["categories"], (
        "the span retains the barrier failure when its journal write fails"
    )


def _acknowledge_scope(
    producer: socket.socket, events_file: Path, failures: list[Exception]
) -> None:
    """Check the sent scope identity and arm it over the real protocol."""
    try:
        packet, rights, _, _ = socket.recv_fds(producer, 16, 1, socket.MSG_CMSG_CLOEXEC)
        try:
            assert packet == b"arm", "the custodian receives an arm request"
            assert len(rights) == 1, "the request carries one scope handle"
            assert os.path.samestat(os.fstat(rights[0]), events_file.stat()), (
                "the custodian receives the placed scope identity"
            )
        finally:
            for descriptor in rights:
                os.close(descriptor)
        producer.sendall(b"armed")
    except (AssertionError, OSError) as error:
        failures.append(error)
        try:
            producer.sendall(b"refused")
        except OSError as send_error:
            failures.append(send_error)


def _verify_failed_release_capacity(
    supervisor: Supervisor, pool: FakePool, events: list[str]
) -> dict[str, object]:
    """Prove a later request uses capacity returned by the failed launch."""
    assert not supervisor.groups.running, "the failed scope is removed"
    assert not supervisor.requests.pending, "request descriptors are released"
    assert supervisor.requests.retained == 0, "no custody fd remains owned"
    assert supervisor.admission.tokens_held() == 0, (
        "the failed launch returns its admission token"
    )

    with pytest.MonkeyPatch.context() as next_patch:
        next_patch.setattr(
            launch,
            "spawn_held",
            mock.Mock(side_effect=OSError(errno.EMFILE, "injected launch pressure")),
        )
        _cycle(supervisor, "spawn")
    assert len(pool.returned) == 2, (
        "the next admission can use capacity returned by strict failure"
    )
    return {
        "returned": len(pool.returned),
        "healthy": supervisor.admission.healthy,
        "events": events,
    }


def _strict_release_failure(_report: int, path: Path) -> object:
    """Prove the real custodian arms a scope before a failed barrier is reclaimed."""
    events: list[str] = []
    responder_errors: list[Exception] = []
    original_abandon = launch.HeldChild.abandon
    original_arm = lease_custody_transport.arm_custody

    def arm(
        scope: Path, control_fd: int
    ) -> lease_custody_transport.CustodyRefusal | None:
        """Accept only the real custodian's acknowledgement of this scope."""
        result = original_arm(scope, control_fd)
        assert result is None, "the custodian armed the placed scope"
        events.append("custody-acknowledged")
        return result

    def fail_release(child: launch.HeldChild) -> None:
        """Inject the barrier failure after strict custody was accepted."""
        del child
        events.append("barrier-failed")
        raise OSError(errno.EPIPE, "injected barrier failure")

    def record_abandon(child: launch.HeldChild) -> str | None:
        """Record cleanup and stop the held scope through its real owner."""
        events.append("scope-abandoned")
        return original_abandon(child)

    with _cycle_supervisor(path) as (supervisor, pool):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(groups, "log", broken_stream().write)
            patch.setattr(cgroups, "wait_for_membership", lambda *_args: True)
            supervisor.groups.custody_arm = arm
            control, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
            with control, producer:
                responder = threading.Thread(
                    target=_acknowledge_scope,
                    args=(
                        producer,
                        path
                        / f"buildlimits-{supervisor.groups.process_id}-g1.scope"
                        / "cgroup.events",
                        responder_errors,
                    ),
                    daemon=True,
                )
                responder.start()
                with pytest.MonkeyPatch.context() as release_patch:
                    release_patch.setattr(launch.HeldChild, "release", fail_release)
                    release_patch.setattr(launch.HeldChild, "abandon", record_abandon)
                    _cycle(
                        supervisor,
                        "release",
                        leased=True,
                        control_fd=control.fileno(),
                    )
                responder.join(timeout=1)
                assert not responder.is_alive(), "the custodian replies to the arm"
                assert not responder_errors, "the scope handle was accepted"
                assert events == [
                    "custody-acknowledged",
                    "barrier-failed",
                    "scope-abandoned",
                ], "the scope is abandoned only after custody was accepted"
                return _verify_failed_release_capacity(supervisor, pool, events)


def test_strict_release_failure_after_custody_returns_capacity(
    tmp_path: Path,
) -> None:
    """Strict acknowledgement, barrier failure and a later request recover cleanly."""
    result = isolated(lambda report: _strict_release_failure(report, tmp_path))
    assert isinstance(result, dict), "the child returns structured fault evidence"
    assert result["returned"] == 2, "the later request recovers the returned capacity"
    assert result["healthy"] is True, (
        "strict release failure preserves admission health"
    )
    expected_events = [
        "custody-acknowledged",
        "barrier-failed",
        "scope-abandoned",
    ]
    assert result["events"] == expected_events, (
        "custody is acknowledged before the failed scope is abandoned"
    )
