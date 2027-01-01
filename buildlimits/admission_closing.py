"""How admission ends: refusing the queue and signalling shutdown.

These transitions share the admission state but decide only how it ends, so
they sit apart from queueing and token accounting.
"""

import typing as typ

from buildlimits.admission_state import Gauges, GroupState
from buildlimits.effects import Effect, Refuse, Shutdown, Terminate

if typ.TYPE_CHECKING:
    from buildlimits.admission_selection import Priority
    from buildlimits.effects import RequestId


class Closing(Gauges):
    """The admission state's closing transitions."""

    __slots__ = ()

    cacheable: dict[RequestId, bool]
    priority: Priority

    def health_failed(self) -> list[Effect]:
        """Stop admitting, refuse the queue, and drain every group.

        Returns
        -------
        list[Effect]
            Refusals for waiting requests, terminations for running groups,
            and a shutdown when nothing remains.
        """
        # The concrete Admission dataclass provides this slot.
        self.healthy = False  # ty: ignore[missing-slot]
        effects = self._refuse_waiting("unhealthy")
        for group in self.groups.values():
            if group.state is GroupState.RUNNING:
                group.cancelled = True
                effects.append(Terminate(group.group_id))
        return effects + self._maybe_shutdown()

    def begin_closing(self) -> list[Effect]:
        """Stop launching and let every running group finish; idempotent.

        Returns
        -------
        list[Effect]
            Nothing while groups remain; otherwise the refusal of what waits.
        """
        if self.closing:
            return []
        # The concrete Admission dataclass provides this slot.
        self.closing = True  # ty: ignore[missing-slot]
        return self._maybe_shutdown()

    def _maybe_shutdown(self) -> list[Effect]:
        """Signal shutdown once an unhealthy or closing supervisor has drained.

        Returns
        -------
        list[Effect]
            Nothing while groups remain or the supervisor is open; otherwise
            what waits is refused as ``restarting`` (nothing ran for it, so its
            requester may retry), then a shutdown.
        """
        if self.admitting or self.groups:
            return []
        return [*self._refuse_waiting("restarting"), Shutdown()]

    def _refuse_waiting(self, reason: str) -> list[Effect]:
        """Refuse and forget every waiting request.

        Returns
        -------
        list[Effect]
            One refusal per waiting request.
        """
        refused: list[Effect] = [Refuse(rid, reason) for rid in self.queue]
        self.queue.clear()
        self.cacheable.clear()
        self.priority.clear()
        return refused
