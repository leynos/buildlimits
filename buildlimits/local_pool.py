"""Local adapter for the selector-driven token-pool port.

LocalPool owns a nonblocking wake pipe and an in-memory grant ledger for one
supervisor. It opens after the supervisor accounting barrier. Admission owns
queue order and cancellation, while this adapter enforces capacity and rejects
foreign or repeated returns. The injectable identity source supports replay.
"""

import contextlib
import os
import typing as typ
import uuid

from buildlimits.pool_port import PoolEvent, PoolFailure, Token

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class LocalPool:
    """Hold up to slots grants on the event-loop thread.

    Admission owns the queue and asks for at most one token at a time.
    Reserve a slot on delivery, so cancellation can still return a late grant.
    """

    def __init__(
        self, slots: int, *, grant_identity: cabc.Callable[[], bytes] | None = None
    ) -> None:
        """Create an empty ledger, for example LocalPool(2) for two groups.

        Creating the wake pipe propagates ``OSError`` if the operating system
        cannot allocate its descriptors.

        Raises
        ------
        ValueError
            The budget is empty.
        """
        if slots < 1:
            msg = "local pool capacity must be positive"
            raise ValueError(msg)
        self._grant_identity = grant_identity or _random_identity
        self._slots = slots
        self._held: dict[bytes, bytes] = {}
        self._generation = 0
        self._pending = False
        self._closed = False
        self.wake_fd, self._writer = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)

    def request(self) -> None:
        """Signal a grant immediately if this request fits the budget.

        Raises
        ------
        OSError
            The pool is closed or a request is pending.
        """
        if self._closed or self._pending:
            msg = "closed pool or duplicate demand"
            raise OSError(msg)
        self._pending = True
        self._notify()

    def _notify(self) -> None:
        """Coalesce notifications while an earlier wake remains unread.

        A full pipe is ignored. Other write errors propagate to the caller.
        """
        if self._pending and len(self._held) < self._slots:
            with contextlib.suppress(BlockingIOError):
                os.write(self._writer, b"!")

    def collect_grants(self) -> list[PoolEvent]:
        """Deliver at most one grant per request, even after several returns.

        Read errors and errors from the injected identity source propagate to
        the caller.

        Returns
        -------
        list[PoolEvent]
            A grant when capacity permits, or a failure on identity collision.
        """
        if not self._pending or len(self._held) >= self._slots:
            return []
        while True:
            try:
                os.read(self.wake_fd, 4096)
            except BlockingIOError:
                break
        self._pending = False
        identity = self._grant_identity()
        if identity in self._held.values():
            return [PoolFailure("duplicate active local grant identity")]
        # Replaying a released identity must never revive an old return right.
        self._generation += 1
        grant = str(self._generation).encode("ascii") + b":" + identity
        self._held[grant] = identity
        return [Token(grant)]

    def give_back(self, token: bytes) -> None:
        """Reject foreign and repeated returns, even after slot reuse.

        Raises
        ------
        OSError
            The grant is unknown.
        """
        if token not in self._held:
            msg = "unknown local grant"
            raise OSError(msg)
        del self._held[token]
        self._notify()

    def budget_is_valid(self) -> bool:
        """Check whether this local budget remains usable.

        Returns
        -------
        bool
            Whether the pool remains open and its budget remains valid.
        """
        return not self._closed

    def close(self) -> None:
        """Discard pending demand only after supervisor shutdown accounting."""
        if not self._closed:
            self._closed = True
            self._pending = False
            self._held.clear()
            os.close(self.wake_fd)
            os.close(self._writer)


def _random_identity() -> bytes:
    """Generate an opaque grant identity at the operating-system boundary.

    Returns
    -------
    bytes
        A random identifier for a single grant.
    """
    return uuid.uuid4().bytes
