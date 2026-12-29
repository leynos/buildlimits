"""Tail kache's ``events.jsonl`` within fixed bounds (ADR 014 D9).

kache appends one JSON object per request to ``<runtime dir>/events.jsonl``.
This module reads that log incrementally and keeps a bounded buffer of what it
saw for :mod:`buildlimits.kache_join` to claim. It never rereads consumed bytes,
never waits for a writer, and treats every irregularity as missing evidence:
a truncated or rotated log is read again from the top, a partial last line
waits for its newline, a malformed or overlong line is counted and skipped, and
a read error leaves the buffer as it was.
"""

import dataclasses as dc
import enum
import types
import typing as typ

from buildlimits.kache_event_buffer import EventBuffer
from buildlimits.kache_tail_counts import TailCounts
from buildlimits.kache_tail_cursor import TailCursor

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import os
    from pathlib import Path

    from buildlimits.kache_file import FileReader
    from buildlimits.kache_join import KacheEvent

MAX_READ_BYTES = 1 << 20
"""The most one refresh reads, so a flood cannot stall a request's end."""

MAX_LINE_BYTES = 1 << 16
"""The longest line accepted; a longer one is dropped whole."""

MAX_EVENTS = 4096
"""The most unclaimed events kept; the oldest is dropped past it."""


class AnchorOutcome(enum.Enum):
    """Whether startup found a boundary, a future log or an unavailable log."""

    ANCHORED = "anchored"
    MISSING = "missing"
    UNAVAILABLE = "unavailable"


@dc.dataclass(frozen=True, slots=True)
class RefreshResult:
    """The visible outcome of a mutating tail refresh."""

    is_caught_up: bool
    has_read_error: bool
    last_gap: float


@dc.dataclass(frozen=True, slots=True)
class TailLimits:
    """Bounds for one refresh, one line and retained event evidence."""

    max_read: int = MAX_READ_BYTES
    max_events: int = MAX_EVENTS
    max_line: int = MAX_LINE_BYTES


class EventTail:
    """An incremental reader of one kache event log."""

    def __init__(
        self,
        path: Path,
        *,
        reader: FileReader,
        limits: TailLimits = TailLimits(),
    ) -> None:
        """Prepare a bounded tail without anchoring or reading the log."""
        self._is_skipping_line = False
        self._max_line = limits.max_line
        self._counter_record = TailCounts()
        self._counts = self._counter_record.values
        self._count_view = types.MappingProxyType(self._counts)
        self.record_read_error = self._counter_record.record_read_error
        self._cursor = TailCursor(path, reader, self._counts)
        self._cursor.max_read = limits.max_read
        self._buffer = EventBuffer(limits.max_events, limits.max_line, self._counts)
        # Expose the buffer's commands directly, preserving its ownership.
        self.claim = self._buffer.claim
        self.prune_before = self._buffer.prune_before
        self._initial_boundary_unknown = False
        self._is_caught_up = True
        self._last_gap = float("-inf")

    def start(self) -> AnchorOutcome:
        """Anchor the existing log before requests are admitted.

        Call this once before admitting requests. The caller records a returned
        unavailable outcome through record_read_error.

        Returns
        -------
        AnchorOutcome
            Anchored, missing until first write, or unavailable after read failure.
        """
        try:
            self._cursor.anchor()
        except FileNotFoundError:
            return AnchorOutcome.MISSING
        except OSError:
            self._initial_boundary_unknown = True
            return AnchorOutcome.UNAVAILABLE
        return AnchorOutcome.ANCHORED

    @property
    def counts(self) -> cabc.Mapping[str, int]:
        """The live evidence counters through an immutable view."""
        return self._count_view

    @property
    def is_caught_up(self) -> bool:
        """Whether the latest refresh consumed a complete visible boundary."""
        return self._is_caught_up

    @property
    def last_gap(self) -> float:
        """The latest sample whose evidence history was incomplete."""
        return self._last_gap

    @property
    def events(self) -> tuple[KacheEvent, ...]:
        """The unclaimed events, oldest first."""
        return tuple(self._buffer.events)

    def refresh_events(self, *, seen_at: float = 0.0) -> RefreshResult:
        """Advance the log and mutate evidence counters within fixed bounds.

        Returns
        -------
        RefreshResult
            Caught-up state and whether this command encountered a read failure.
        """
        previous = self._counts.copy()
        self._is_caught_up = False
        self._refresh(seen_at)
        # A lost event can belong to any request spanning this refresh.
        if not self.is_caught_up or any(
            self.counts[key] != previous[key]
            for key in ("malformed", "overflow", "resyncs", "read_errors")
        ):
            self._last_gap = seen_at
        if self._initial_boundary_unknown and self.is_caught_up:
            self._last_gap = seen_at
            self._initial_boundary_unknown = False

        return RefreshResult(
            self.is_caught_up,
            self.counts["read_errors"] != previous["read_errors"],
            self.last_gap,
        )

    def _refresh(self, seen_at: float) -> None:
        """Advance the cursor only through whole lines."""
        try:
            snapshot = self._cursor.read_snapshot()
        except FileNotFoundError:
            return
        except OSError:
            self.record_read_error()
            return
        if snapshot is None:
            self.record_read_error()
            return
        status, path_status, chunk = snapshot
        self._cursor.follow(status)
        if self.offset == 0:
            self._is_skipping_line = False
        if self._snapshot_was_invalidated(status, path_status):
            self._cursor.follow(
                path_status, force_resync=path_status.st_size < status.st_size
            )
            if self.offset == 0:
                self._is_skipping_line = False
            return
        has_partial_line = self._consume(chunk, seen_at)
        self._is_caught_up = self.offset >= path_status.st_size and not has_partial_line

    def _snapshot_was_invalidated(
        self, opened: os.stat_result, current: os.stat_result
    ) -> bool:
        """Check that bytes still belong to the opened inode and cursor.

        Returns
        -------
        bool
            Whether replacement or shrink invalidated this bounded snapshot.
        """
        identity_changed = (current.st_dev, current.st_ino) != (
            opened.st_dev,
            opened.st_ino,
        )
        return (
            identity_changed
            or current.st_size < opened.st_size
            or current.st_size < self.offset
        )

    def _consume(self, chunk: bytes, seen_at: float) -> bool:
        """Split whole lines and report whether an incomplete tail was read.

        Returns
        -------
        bool
            Whether the read ended in a line that has not reached a newline.
        """
        end = chunk.rfind(b"\n") + 1
        if end == 0:
            if not self._is_skipping_line and len(chunk) > self._max_line:
                self._counts["malformed"] += 1
                self._is_skipping_line = True
            if self._is_skipping_line:
                self._cursor.advance(len(chunk))
            return bool(chunk)
        start = chunk.find(b"\n") + 1 if self._is_skipping_line else 0
        self._is_skipping_line = False
        self._cursor.advance(end)
        for raw in chunk[start:end].splitlines():
            self._buffer.append(raw, seen_at)
        return end < len(chunk)

    @property
    def offset(self) -> int:
        """The consumed position of the filesystem cursor."""
        return self._cursor.offset
