"""Supply product doubles for test_lease_custody_state_machine.

HeldChild models the launch barrier and process exit. ScopeManager models
scope creation and membership. ProducerCustodian acknowledges transferred
scope custody. NoopRanker isolates OOM ranking so the generated lifecycle can
exercise adapter and Groups ownership without a real manager.
"""

import contextlib
import os
import socket
import threading
from pathlib import Path

from buildlimits.descriptors import close_all


class HeldChild:
    """Record the supervisor's real barrier, reap and close calls."""

    pid = 4_194_305
    errors = None

    def __init__(self) -> None:
        """Start at the launch barrier with no child status available."""
        self.is_released = False
        self.has_exited = False
        self.is_reaped = False
        self.is_closed = False
        self.is_abandoned = False

    def release(self) -> None:
        """Record that Groups opened the held compiler barrier."""
        self.is_released = True

    def reap(self) -> int | None:
        """Return a wait status after child exit.

        Returns
        -------
        int | None
            A successful wait status once the child has exited, or ``None``
            while it remains live or after its status was already collected.
        """
        if self.has_exited and not self.is_reaped:
            self.is_reaped = True
            return 0
        return None

    def abandon(self) -> None:
        """Record abandonment if a generated sequence ends before release."""
        self.is_abandoned = True

    def close(self) -> None:
        """Record descriptor cleanup after the scope is verified empty."""
        if self.is_closed:
            return
        self.is_closed = True


class ScopeManager:
    """Create a small cgroup.events file for the real Groups drain checks."""

    def __init__(self, slice_dir: Path) -> None:
        """Remember where Groups will look for the created scope."""
        self.slice_dir = Path(slice_dir)

    def start_scope(self, unit: str, _pid: int, _slice_unit: str) -> None:
        """Create one populated scope at the unit path chosen by Groups."""
        scope_dir = self.slice_dir / unit
        scope_dir.mkdir()
        (scope_dir / "cgroup.events").write_text("populated 1\nfrozen 0\n")


class ProducerCustodian:
    """Witness the arm exchange and hold a test fence until scope drain.

    The producer is external to Buildlimits. This double exercises the real
    ``lease_custody_transport.arm_custody`` socket and cgroup.events descriptor
    boundary; it does not
    claim to prove another repository's persistent-fence implementation.
    """

    def __init__(self, channel: socket.socket) -> None:
        """Start one listener for the actual arm request from placement."""
        self.channel = channel
        self.armed = threading.Event()
        self.drained = threading.Event()
        self.stop = threading.Event()
        self.fence_live = False
        self.error: Exception | None = None
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        """Acknowledge only a populated scope, then retain the fence to empty."""
        events_fd = None
        try:
            events_fd = self._receive_scope_descriptor()
            if events_fd is not None and self._acknowledge_scope(events_fd):
                self._wait_for_scope_drain(events_fd)
        except (OSError, ValueError) as error:
            if not self.stop.is_set():
                self.error = error
        finally:
            if events_fd is not None:
                os.close(events_fd)

    def _receive_scope_descriptor(self) -> int | None:
        """Validate the arm packet and retain its one read-only scope right.

        Returns
        -------
        int | None
            The received scope descriptor, or ``None`` after a refusal.
        """
        packet, rights, _flags, _address = socket.recv_fds(self.channel, 8, 1)
        if packet == b"arm" and len(rights) == 1:
            return rights[0]
        close_all(rights)
        self._refuse(AssertionError("arm carries one scope descriptor"))
        return None

    def _acknowledge_scope(self, events_fd: int) -> bool:
        """Acknowledge only a populated scope and retain a fence witness.

        Returns
        -------
        bool
            Whether the producer sent the exact acknowledgement.
        """
        if not self._scope_is_populated(events_fd):
            self._refuse(AssertionError("arming receives the populated scope"))
            return False
        self.fence_live = True
        self.armed.set()
        self.channel.send(b"armed")
        return True

    def _wait_for_scope_drain(self, events_fd: int) -> None:
        """Keep the witness fence until the original scope reads empty."""
        while not self.stop.wait(0.005):
            if not self._scope_is_populated(events_fd):
                self.fence_live = False
                self.drained.set()
                return

    def _refuse(self, error: Exception) -> None:
        """Retain a bounded test failure and decline the arm packet."""
        self.error = error
        self.channel.send(b"refuse")

    @staticmethod
    def _scope_is_populated(events_fd: int) -> bool:
        """Read the original scope descriptor without relying on its path.

        Returns
        -------
        bool
            Whether the original cgroup events descriptor reports a live scope.
        """
        os.lseek(events_fd, 0, os.SEEK_SET)
        return b"populated 1" in os.read(events_fd, 256)

    def close(self) -> None:
        """Stop the external participant and release its received descriptor."""
        self.stop.set()
        with contextlib.suppress(OSError):
            self.channel.shutdown(socket.SHUT_RDWR)
        self.thread.join(timeout=1)
        self.channel.close()


class NoopRanker:
    """Keep generated children independent of host OOM ranking support."""

    @staticmethod
    def rank(_pid: int, _score: int, *, group_id: str) -> None:
        """Accept the actual placement rank request without host mutation."""
        del group_id
