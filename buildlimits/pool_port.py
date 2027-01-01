"""Token-pool port used by the supervisor admission path.

Token carries an opaque grant identity, PoolFailure a terminal error, and
PoolEvent is their union. PoolPort owns asynchronous request, wake and return
operations. The supervisor uses this contract for LocalPool and TokenPool,
so admission decisions depend only on observed grants and permission values.
"""

import dataclasses as dc
import typing as typ


@dc.dataclass(frozen=True, slots=True)
class Token:
    """A token read from the pool.

    Attributes
    ----------
    value : bytes
        Opaque grant identity, returned unchanged.
    """

    value: bytes


@dc.dataclass(frozen=True, slots=True)
class PoolFailure:
    """The pool can no longer be used.

    Attributes
    ----------
    reason : str
        A human-readable description.
    """

    reason: str


type PoolEvent = Token | PoolFailure


class PoolPort(typ.Protocol):
    """Supply grants while the caller owns each outstanding demand.

    Callers return every grant exactly once with its unchanged identity, and
    settle ownership before closing the port. Adapters define budget storage.
    """

    @property
    def wake_fd(self) -> int:
        """Expose the readable end registered with the selector."""
        ...

    def request(self) -> None:
        """Request one grant without blocking the loop."""
        ...

    def collect_grants(self) -> list[PoolEvent]:
        """Consume outstanding demand and collect grants or terminal errors.

        Collecting can reserve capacity for a delivered grant. The caller
        owns every returned grant until it returns the unchanged identity,
        including a grant collected after its request was cancelled.
        """
        ...

    def give_back(self, token: bytes) -> None:
        """Return the unchanged identity or raise OSError."""
        ...

    def budget_is_valid(self) -> bool:
        """Report whether the original budget remains valid.

        An unavailable budget observation propagates ``OSError``. Callers
        retain the cause when reporting pool health.

        Returns
        -------
        bool
            Whether the original budget can still be used. ``False`` reports a
            budget that can no longer admit work.
        """
        ...

    def close(self) -> None:
        """Finish ownership once accounting permits shutdown."""
        ...
