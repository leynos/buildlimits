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
    """One outstanding demand, one event and one return per grant."""

    @property
    def wake_fd(self) -> int:
        """Expose the readable end registered with the selector."""
        ...

    def request(self) -> None:
        """Request one grant without blocking the loop."""
        ...

    def collect_grants(self) -> list[PoolEvent]:
        """Collect outstanding grants or terminal errors."""
        ...

    def give_back(self, token: bytes) -> None:
        """Return the unchanged identity or raise OSError."""
        ...

    def budget_is_valid(self) -> bool:
        """Report whether the original budget remains valid.

        An external device identity read propagates ``OSError`` when the path
        cannot be inspected. Callers retain the cause when reporting pool
        health.

        Returns
        -------
        bool
            Whether the original budget can still be used. ``False`` reports a
            closed local budget or a different device identity.
        """
        ...

    def close(self) -> None:
        """Finish ownership once accounting permits shutdown."""
        ...
