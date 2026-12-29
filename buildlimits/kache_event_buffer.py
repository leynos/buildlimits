"""Bounded parsed evidence retention and explicit claim commands."""

import collections
import typing as typ

from buildlimits.kache_event_parser import parse_event

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.kache_join import KacheEvent


class EventBuffer:
    """Retain a bounded sequence and account for discarded evidence."""

    def __init__(self, limit: int, max_line: int, counts: dict[str, int]) -> None:
        """Share the source counter record and bound retained parsed events."""
        self.events: collections.deque[KacheEvent] = collections.deque(maxlen=limit)
        self.max_line = max_line
        self.counts = counts

    def append(self, raw: bytes, seen_at: float) -> None:
        """Buffer one line as an event, or count it as malformed."""
        if len(raw) > self.max_line:
            self.counts["malformed"] += 1
            return
        event = parse_event(raw.decode("utf-8", "replace"), seen_at=seen_at)
        if event is None:
            self.counts["malformed"] += 1
            return
        if len(self.events) == self.events.maxlen:
            self.counts["overflow"] += 1
        self.events.append(event)
        self.counts["events"] += 1

    def claim(self, events: cabc.Iterable[KacheEvent]) -> None:
        """Remove events a request has consumed."""
        for event in events:
            if event in self.events:
                self.events.remove(event)

    def prune_before(self, moment: float) -> None:
        """Drop events older than ``moment``, counting each as unclaimed."""
        while self.events and self.events[0].at < moment:
            self.events.popleft()
            self.counts["unclaimed"] += 1
