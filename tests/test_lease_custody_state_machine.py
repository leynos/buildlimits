"""Generate strict-lease lifetimes through adapter and Groups APIs.

LeaseCustodyLifecycle drives a real buildlimits.adapter exchange through
queued placement, custody acknowledgement, child release, reap and scope
drain. Hypothesis transitions vary completion order while invariants preserve
the held barrier, descriptor ownership and custody before child execution.
lease_custody_state_machine_helpers provides isolated product doubles.
"""

import contextlib
import selectors
import shutil
import socket
import tempfile
import threading
import time
import typing as typ
from pathlib import Path
from unittest import mock

from hypothesis import HealthCheck, settings
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from lease_custody_state_machine_helpers import (
    HeldChild,
    NoopRanker,
    ProducerCustodian,
    ScopeManager,
)
from request_helpers import launch_pending

from buildlimits import adapter, adapter_execution, cgroups, launch, protocol
from buildlimits.adapter_invocation import Invocation
from buildlimits.config import SupervisorConfig
from buildlimits.descriptors import close_all
from buildlimits.groups import Groups, Running
from buildlimits.lease_custody_transport import arm_custody

if typ.TYPE_CHECKING:
    from buildlimits.oom_rank import OomRanker
    from buildlimits.requesters import Pending
    from buildlimits.systemd import UserManager


class LeaseCustodyLifecycle(RuleBasedStateMachine):
    """Exercise the request, custody, barrier and drain product boundaries."""

    def __init__(self) -> None:
        """Send a real strict adapter request before generating lifecycle steps."""
        super().__init__()
        try:
            self._setup_group_product()
            self._setup_lifecycle_state()
            self._start_adapter_request()
        except BaseException:
            if hasattr(self, "adapter_thread"):
                with contextlib.suppress(OSError):
                    self._reply(
                        protocol.Refused(
                            reason="test_cleanup", message="construction failed"
                        )
                    )
                self.adapter_thread.join(timeout=2)
            self._close_unplaced_rights()
            self._close_test_resources()
            raise

    def _setup_group_product(self) -> None:
        """Prepare Groups, its temporary slice, and a held child double."""
        self.slice_dir = Path(tempfile.mkdtemp(prefix="buildlimits-lease-"))
        self.selector = selectors.DefaultSelector()
        self.manager = ScopeManager(self.slice_dir)
        self.groups = Groups(
            SupervisorConfig(cache_mode="direct"),
            typ.cast("UserManager", self.manager),
            self.selector,
            time.monotonic,
        )
        self.groups.slice_dir = self.slice_dir
        self.groups.oom_ranker = typ.cast("OomRanker", NoopRanker())
        self.groups.custody_arm = arm_custody
        self.child = HeldChild()

    def _setup_lifecycle_state(self) -> None:
        """Initialize the generated product lifecycle and adapter result fields."""
        self.running: Running | None = None
        self.scope_dir: Path | None = None
        self.is_placed = False
        self.is_released = False
        self.is_reaped = False
        self.is_drain_checked = False
        self.is_drained = False
        self.is_removed = False
        self.queued_reply_sent = False
        self.finished_reply_sent = False
        self.adapter_result: int | None = None
        self.adapter_error: adapter.AdapterError | None = None

    def _start_adapter_request(self) -> None:
        """Start the adapter and retain its decoded Pending request."""
        self.adapter_socket, self.supervisor_socket = socket.socketpair()
        self.adapter_socket.settimeout(5)
        self.supervisor_socket.settimeout(5)
        self.control_socket, producer_socket = socket.socketpair(
            type=socket.SOCK_SEQPACKET
        )
        try:
            self.producer = ProducerCustodian(producer_socket)
        except BaseException:
            producer_socket.close()
            raise
        self.patches = [
            mock.patch.object(adapter, "connect", return_value=self.adapter_socket),
            mock.patch.object(
                adapter_execution,
                "observe_signals",
                return_value=contextlib.nullcontext(),
            ),
            mock.patch.object(launch, "spawn_held", return_value=self.child),
            mock.patch.object(cgroups, "wait_for_membership", return_value=True),
        ]
        for patcher in self.patches:
            patcher.start()

        worker = threading.Thread(target=self._run_adapter, daemon=True)
        worker.start()
        self.adapter_thread = worker
        self.entry = self._receive_pending_request()
        self._reply(protocol.Queued(position=0))
        self.queued_reply_sent = True

    def _receive_pending_request(self) -> Pending:
        """Decode the adapter frame and split its final control descriptor."""
        frame = protocol.recv_frame(self.supervisor_socket)
        assert frame is not None, "the adapter sends its strict request"
        body, rights = frame
        self.received_rights = rights
        request = protocol.decode_request(body)
        assert isinstance(request, protocol.CompileRequest), (
            "the adapter request decodes as a compile request"
        )
        assert request.leased, "the control right selects strict custody"
        assert not request.cacheable, "strict work bypasses configured caches"
        assert len(rights) == len(request.fd_targets) + 1, (
            "the control descriptor follows compiler target rights"
        )
        entry = launch_pending(
            request.argv,
            request.env,
            cacheable=request.cacheable,
            label=request.label,
        )
        entry.request = request
        entry.fds = rights[:-1]
        entry.control_fd = rights[-1]
        entry.conn = self.supervisor_socket
        return entry

    def _run_adapter(self) -> None:
        """Run the actual strict one-shot adapter entry point."""
        try:
            self.adapter_result = adapter.run_strict_once(
                Invocation(("/bin/true",), cacheable=False, env={}),
                control=self.control_socket.fileno(),
            )
        except adapter.AdapterError as error:
            self.adapter_error = error

    def _reply(self, reply: protocol.Reply) -> None:
        """Send a real framed supervisor reply to the adapter thread."""
        self.supervisor_socket.sendall(protocol.encode_reply(reply))

    def place_queued_request(self) -> None:
        """Place the decoded adapter request and acknowledge it while held."""
        result = self.groups.place(self.entry, "g1", cached=False)
        assert isinstance(result, Running), "successful arm returns a tracked group"
        self.running = result
        self.scope_dir = result.scope_dir
        self.is_placed = True
        assert self.producer.armed.wait(timeout=2), "actual custody arm was observed"
        assert self.producer.error is None, "producer accepted the populated scope"
        self._reply(protocol.Admitted(group="g1", cached=False))

    def _require_running(self) -> Running:
        """Return the tracked group required by a generated transition."""
        assert self.running is not None, "the lifecycle still owns its group"
        return self.running

    def _require_scope_dir(self) -> Path:
        """Return the scope directory required by a generated transition."""
        assert self.scope_dir is not None, "placement records the scope directory"
        return self.scope_dir

    def _assert_fence_retired(self) -> None:
        """Keep the external producer fence retired after the scope drains."""
        assert not self.producer.fence_live, "the producer fence stays retired"

    @precondition(lambda self: not self.is_placed)
    @rule()
    def queued_request_is_placed_and_armed(self) -> None:
        """Place the request only after the actual arm acknowledgement."""
        self.place_queued_request()

    @precondition(lambda self: self.is_placed and not self.is_released)
    @rule()
    def admitted_group_releases_its_barrier(self) -> None:
        """Release the child after Groups returns from custody arm."""
        assert self.groups.release(self._require_running()), (
            "the held child's release succeeds"
        )
        self.is_released = True

    @precondition(
        lambda self: (
            self.is_released and not self.is_drain_checked and not self.is_drained
        )
    )
    @rule()
    def populated_scope_keeps_group_and_fence_live(self) -> None:
        """Keep the group and producer fence while the actual scope is populated."""
        assert cgroups.is_populated(self._require_scope_dir()), (
            "the fake cgroup is populated"
        )
        assert not self.groups.advance({"g1"}), "populated work is not drained"
        assert self.groups.running.get("g1") is self.running, (
            "a populated group remains owned by Groups"
        )
        assert self.producer.fence_live, "the producer test fence still blocks cleanup"
        self.is_drain_checked = True

    @precondition(lambda self: self.is_released and not self.is_reaped)
    @rule()
    def ended_leader_is_reaped_without_retiring_its_scope(self) -> None:
        """Groups.reap records leader exit but keeps scope ownership."""
        running = self._require_running()
        self.child.has_exited = True
        ended = self.groups.reap()
        assert len(ended) == 1 and ended[0][0] is running, (
            "Groups.reap reports the finished leader"
        )
        assert ended[0][1].code == 0, "the group records the child exit status"
        assert self.groups.running.get("g1") is running, (
            "reaping the leader does not prove scope drain"
        )
        self.is_reaped = True

    @precondition(lambda self: self.is_released and not self.is_drained)
    @rule()
    def empty_scope_is_the_drain_boundary(self) -> None:
        """Observe populated zero through Groups and the producer's descriptor."""
        events = self._require_scope_dir() / "cgroup.events"
        events.write_text("populated 0\nfrozen 0\n")
        assert self.producer.drained.wait(timeout=2), (
            "the custodian's original scope descriptor observes emptiness"
        )
        self._assert_fence_retired()
        assert self.groups.advance({"g1"}) == ["g1"], (
            "Groups reports the exact verified-empty scope"
        )
        assert self.groups.running.get("g1") is self.running, (
            "the caller removes ownership only after the drain result"
        )
        self.is_drained = True

    @precondition(
        lambda self: self.is_reaped and self.is_drained and not self.is_removed
    )
    @rule()
    def removed_group_finishes_the_adapter_request(self) -> None:
        """Remove drained work and return Finished through the adapter protocol."""
        assert self.groups.running.get("g1") is self._require_running(), (
            "the drained group remains owned until removal"
        )
        self.groups.remove("g1")
        self.is_removed = True
        assert self.child.is_closed, "remove closes the launch child's resources"
        assert "g1" not in self.groups.running, "remove forgets the drained group"
        self._reply(protocol.Finished(exit=protocol.Exit(code=0)))
        self.finished_reply_sent = True
        self.adapter_thread.join(timeout=2)
        assert not self.adapter_thread.is_alive(), "the adapter consumes Finished"
        assert self.adapter_error is None, "the actual adapter completes cleanly"
        assert self.adapter_result == 0, "the adapter returns the compiler status"

    @precondition(lambda self: self.is_removed)
    @rule()
    def completed_lifecycle_stays_retired(self) -> None:
        """Preserve the product's retired state after the request completes."""
        assert self.child.is_closed, "retired launch resources stay closed"

    @invariant()
    def product_ownership_matches_the_lifecycle_boundary(self) -> None:
        """Adapter wait, Groups ownership and custody fence agree at each step."""
        if not self.is_placed:
            assert self.queued_reply_sent, "the adapter received queued progress"
            assert self.adapter_thread.is_alive(), "queued work still awaits admission"
        if self.is_placed and not self.is_removed:
            assert self.groups.running.get("g1") is self.running, (
                "Groups owns a scope until remove"
            )
            assert not self.child.is_abandoned, "successful custody keeps the child"
            assert self.producer.armed.is_set(), "arming precedes every later phase"
            assert self.child.is_released == self.is_released, (
                "the launch barrier follows the actual Groups.release call"
            )
            if not self.is_drained:
                assert self.producer.fence_live, (
                    "populated scope retains producer fence"
                )
        if self.is_removed:
            assert not self.groups.running, "the product owner has no retired group"
            assert self.child.is_closed, "removed launch resources are closed"
            assert self.finished_reply_sent, "the adapter gets a terminal reply"

    def teardown(self) -> None:
        """Finish any generated prefix and release every test-owned resource."""
        try:
            self._finish_generated_prefix()
            self.adapter_thread.join(timeout=2)
        finally:
            self._close_unplaced_rights()
            self._close_test_resources()

    def _finish_generated_prefix(self) -> None:
        """Complete the adapter exchange for a generated lifecycle prefix."""
        if self.finished_reply_sent:
            return
        if self.is_placed:
            self._finish_placed_group()
            return
        self._reply(
            protocol.Refused(reason="test_cleanup", message="generated prefix ended")
        )

    def _finish_placed_group(self) -> None:
        """Drain and remove a placed group before replying to the adapter."""
        running = self._require_running()
        if not self.is_released:
            self.groups.release(running)
        (self._require_scope_dir() / "cgroup.events").write_text(
            "populated 0\nfrozen 0\n"
        )
        if not self.is_reaped:
            self.child.has_exited = True
            self.groups.reap()
        self.groups.advance({"g1"})
        self.groups.remove("g1")
        self._reply(protocol.Finished(exit=protocol.Exit(code=0)))
        self.finished_reply_sent = True

    def _close_unplaced_rights(self) -> None:
        """Close descriptor copies that Groups never took from the request."""
        if getattr(self, "is_placed", False):
            return
        if not hasattr(self, "entry"):
            close_all(getattr(self, "received_rights", ()))
            return
        close_all(self.entry.fds)
        if self.entry.control_fd is not None:
            close_all((self.entry.control_fd,))
        self.entry.fds = []
        self.entry.control_fd = None

    def _close_test_resources(self) -> None:
        """Close sockets, selector, patches and temporary scope files."""
        for name in (
            "producer",
            "control_socket",
            "supervisor_socket",
            "adapter_socket",
            "selector",
        ):
            resource = getattr(self, name, None)
            if resource is not None:
                resource.close()
        for patcher in reversed(getattr(self, "patches", ())):
            patcher.stop()
        thread = getattr(self, "adapter_thread", None)
        if thread is not None:
            thread.join(timeout=2)
        directory = getattr(self, "slice_dir", None)
        if directory is not None:
            shutil.rmtree(directory)


TestLeaseCustodyLifecycle = LeaseCustodyLifecycle.TestCase
TestLeaseCustodyLifecycle.settings = settings(
    max_examples=30,
    stateful_step_count=12,
    deadline=None,
    # Each phase permits only a small subset of transitions by design.
    suppress_health_check=[HealthCheck.filter_too_much],
)
