"""Capabilities used by placement, leader recovery and scope drain.

Each consumer sees only the part of the Linux resource owner it needs.
No protocol owns tokens or requires a child handle or a filesystem path.
"""

import dataclasses as dc
import enum
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt

    from buildlimits.effects import Exit
    from buildlimits.pending_request import Pending


type WallClock = cabc.Callable[[], dt.datetime]


class Population(enum.Enum):
    """Only EMPTY authorizes reporting an empty scope to admission."""

    EMPTY = enum.auto()
    POPULATED = enum.auto()


class Held(typ.Protocol):
    """Opaque placement receipt with a bounded abandonment diagnostic."""

    exec_error: str | None


class CacheNotice(typ.Protocol):
    """The bounded cache notice attached to an admission reply."""

    def __call__(self, entry: Pending, *, cached: bool) -> str:
        """Describe fallback without changing the admission decision."""
        ...


@dc.dataclass(frozen=True, slots=True)
class PlacementInputs:
    """Observations bound by composition before the placement workflow runs."""

    wall_clock: WallClock
    refresh_guard: cabc.Callable[[], None]
    cache_notice: CacheNotice


class Placement[Receipt: Held](typ.Protocol):
    """A successful placement must be abandoned or released exactly once."""

    def place(self, entry: Pending, group_id: str, *, cached: bool) -> Receipt | None:
        """Hold the child until placement is verified, or clean up on failure."""
        ...

    def abandon_held(self, running: Receipt) -> None:
        """Consume the held child when its requester disappears."""
        ...

    def release(self, running: Receipt) -> bool:
        """Release after the reply, abandoning on failure."""
        ...


class Deadline(typ.Protocol):
    """The escalation deadline lives on the original group record."""

    group_id: str
    kill_at: float | None


class SignalControl(typ.Protocol):
    """Signal-only control, e.g. graceful termination does not read population."""

    def signal_scope(self, group_id: str, *, force: bool) -> None:
        """Request graceful termination or escalate a due cancellation.

        Raises
        ------
        OSError
            If Linux cannot deliver the requested termination signal.
        KeyError
            If the requested signal has no registered scope owner.
        """
        ...


class ScopeControl(SignalControl, typ.Protocol):
    """Signals and observed population for one pass over draining groups."""

    def observe_population(self, group_id: str) -> Population:
        """Read membership without changing compiler-group lifecycle state.

        Implementations may record observation metrics. For example, the Linux
        drain adapter records an empty-check attempt, while a direct Scopes
        query records none. Observation failures retain their original error.

        Raises
        ------
        OSError
            If signalling or membership observation fails.
        KeyError
            If the scope is no longer registered.
        """
        ...


class LeaderControl(typ.Protocol):
    """Group operations required to recover lost admission effects."""

    def reap(self) -> cabc.Iterable[tuple[Deadline, Exit]]:
        """Consume each leader exit once, retaining its scope."""
        ...

    def retry_termination(self, group_id: str) -> None:
        """Retry only if a group exists without an armed deadline."""
        ...


class DrainControl(typ.Protocol):
    """Report the final observation before relinquishing scope resources."""

    def signal_due_and_observe_empty(self, draining: cabc.Container[str]) -> list[str]:
        """Report verified empty draining scopes only."""
        ...

    def remove(self, group_id: str) -> None:
        """Close resources after the final observation."""
        ...
