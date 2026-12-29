"""Retention and eviction for admitted kache request windows."""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.kache_join import AdmittedRequest

MAX_REMEMBERED = 1024
HORIZON_SECONDS = 30.0


@dc.dataclass(slots=True)
class RememberedRequest:
    """One admitted request and whether its evidence was collected."""

    request: AdmittedRequest
    can_join: bool = True
    is_collected: bool = False


class RequestLedger:
    """Retain writer windows and the horizon invalidated by eviction."""

    def __init__(self, slack: float) -> None:
        """Create an empty registry with the configured window widening."""
        self.slack = slack
        self.requests: dict[str, RememberedRequest] = {}
        self.lost_until = float("-inf")

    def remember(self, entry: RememberedRequest) -> None:
        """Withhold windows that could include an evicted writer's events."""
        self.requests[entry.request.group_id] = entry
        while len(self.requests) > MAX_REMEMBERED:
            oldest = next(
                (
                    group
                    for group, item in self.requests.items()
                    if item.request.ended is not None
                ),
                None,
            )
            if oldest is None:
                break
            ended = self.requests.pop(oldest).request.ended
            if ended is not None:
                self.lost_until = max(self.lost_until, ended + self.slack)

    def expire(self, now: float, prune_events: cabc.Callable[[float], None]) -> None:
        """Expire old requests, then prune events before the same horizon.

        For example, an ended writer beyond the horizon is forgotten before
        the event-buffer command removes evidence that no live request needs.
        """
        live = [
            item.request.started
            for item in self.requests.values()
            if item.request.ended is None
        ]
        floor = min(live, default=now) - self.slack
        cutoff = min(floor, now - HORIZON_SECONDS)
        for group, item in tuple(self.requests.items()):
            ended = item.request.ended
            if ended is not None and ended + self.slack < cutoff:
                del self.requests[group]
        prune_events(cutoff)
