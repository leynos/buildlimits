"""Tail kache's ``events.jsonl`` within fixed bounds (ADR 014 D9).

kache appends one JSON object per request to ``<runtime dir>/events.jsonl``.
This module reads that log incrementally and keeps a bounded buffer of what it
saw for :mod:`buildlimits.kache_join` to claim. It never rereads consumed bytes,
never waits for a writer, and treats every irregularity as missing evidence:
a truncated or rotated log is read again from the top, a partial last line
waits for its newline, a malformed or overlong line is counted and skipped, and
a read error leaves the buffer as it was.
"""

import collections
import dataclasses as dc
import stat
import typing as typ

from buildlimits.kache_event_parser import parse_event
from buildlimits.kache_file import FileReader, OSFileReader

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import os
    from pathlib import Path

    from buildlimits.kache_join import KacheEvent

MAX_READ_BYTES = 1 << 20
"""The most one refresh reads, so a flood cannot stall a request's end."""

MAX_LINE_BYTES = 1 << 16
"""The longest line accepted; a longer one is dropped whole."""

MAX_EVENTS = 4096
"""The most unclaimed events kept; the oldest is dropped past it."""

_COUNTS = (
    "events",
    "malformed",
    "resyncs",
    "overflow",
    "unclaimed",
    "read_errors",
)


@dc.dataclass(frozen=True, slots=True)
class RefreshResult:
    """The visible outcome of a mutating tail refresh."""

    is_caught_up: bool
    has_read_error: bool


class EventTail:
    """An incremental reader of one kache event log."""

    def __init__(
        self,
        path: Path,
        *,
        max_read: int = MAX_READ_BYTES,
        max_events: int = MAX_EVENTS,
        max_line: int = MAX_LINE_BYTES,
    ) -> None:
        """Start at the end of an existing log, or at the top of a future one."""
        self._path = path
        self._reader: FileReader = OSFileReader()
        self._is_skipping_line = False
        self._max_read = max_read
        self._max_line = max_line
        self._buffer: collections.deque[KacheEvent] = collections.deque(
            maxlen=max_events
        )
        self.counts: dict[str, int] = dict.fromkeys(_COUNTS, 0)
        self.offset = 0
        self._identity: tuple[int, int] | None = None
        self._initial_boundary_unknown = False
        self.is_caught_up = True
        self.last_gap = float("-inf")

    def start(self, reader: FileReader | None = None) -> None:
        """Anchor the existing log before requests are admitted.

        An injected reader replaces the filesystem boundary for this tail.
        """
        if reader is not None:
            self._reader = reader
        try:
            status = self._reader.stat(self._path)
        except FileNotFoundError:
            return
        except OSError:
            self.counts["read_errors"] += 1
            self._initial_boundary_unknown = True
            return
        self._identity = (status.st_dev, status.st_ino)
        self.offset = status.st_size

    @property
    def events(self) -> tuple[KacheEvent, ...]:
        """The unclaimed events, oldest first."""
        return tuple(self._buffer)

    def read_new(self, *, seen_at: float = 0.0) -> RefreshResult:
        """Advance the log and mutate evidence counters within fixed bounds.

        Returns
        -------
        RefreshResult
            Caught-up state and whether this command encountered a read failure.
        """
        previous = self.counts.copy()
        self.is_caught_up = False
        self._refresh(seen_at)
        # A lost event can belong to any request spanning this refresh.
        if not self.is_caught_up or any(
            self.counts[key] != previous[key]
            for key in ("malformed", "overflow", "resyncs", "read_errors")
        ):
            self.last_gap = seen_at
        if self._initial_boundary_unknown and self.is_caught_up:
            self.last_gap = seen_at
            self._initial_boundary_unknown = False

        return RefreshResult(
            self.is_caught_up, self.counts["read_errors"] != previous["read_errors"]
        )

    def _refresh(self, seen_at: float) -> None:
        """Advance the cursor only through whole lines."""
        try:
            snapshot = self._read_snapshot()
        except FileNotFoundError:
            return
        except OSError:
            self.counts["read_errors"] += 1
            return
        if snapshot is None:
            self.counts["read_errors"] += 1
            return
        status, path_status, chunk = snapshot
        # Bind the bytes to the opened inode and reject a shrink during the read.
        identity_changed = (path_status.st_dev, path_status.st_ino) != (
            status.st_dev,
            status.st_ino,
        )
        size_shrank = path_status.st_size < status.st_size
        cursor_was_invalidated = (
            identity_changed or size_shrank or path_status.st_size < self.offset
        )
        if cursor_was_invalidated:
            self._follow(path_status, force_resync=size_shrank)
            return
        has_partial_line = self._consume(chunk, seen_at)
        self.is_caught_up = self.offset >= path_status.st_size and not has_partial_line

    def _read_snapshot(
        self,
    ) -> tuple[os.stat_result, os.stat_result, bytes] | None:
        """Read one bounded snapshot from a regular event log.

        Returns
        -------
        tuple[os.stat_result, os.stat_result, bytes] | None
            The opened-file status, path status after the read, and bounded bytes.
            A non-regular path returns ``None`` without reading it.
        """
        # A stray FIFO at the log path must not stall the supervisor.
        with self._reader.open(self._path) as descriptor:
            status = self._reader.fstat(descriptor)
            if not stat.S_ISREG(status.st_mode):
                return None
            self._follow(status)
            self._reader.seek(descriptor, self.offset)
            chunk = self._reader.read(descriptor, self._max_read)
            path_status = self._reader.stat(self._path)
            return status, path_status, chunk

    def _follow(self, status: os.stat_result, *, force_resync: bool = False) -> None:
        """Rewind when identity changes or an observed truncation invalidates it."""
        if self._identity is None:
            self.offset = 0
        elif force_resync or self._is_replaced(status):
            self.counts["resyncs"] += 1
            self.offset = 0
        if self.offset == 0:
            self._is_skipping_line = False
        self._identity = (status.st_dev, status.st_ino)

    def _is_replaced(self, status: os.stat_result) -> bool:
        """Say whether the file at the path is no longer the one being read.

        Returns
        -------
        bool
            ``True`` for a new file identity or a file shorter than the offset.
        """
        return (
            status.st_dev,
            status.st_ino,
        ) != self._identity or status.st_size < self.offset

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
                self.counts["malformed"] += 1
                self._is_skipping_line = True
            if self._is_skipping_line:
                self.offset += len(chunk)
            return bool(chunk)
        start = chunk.find(b"\n") + 1 if self._is_skipping_line else 0
        self._is_skipping_line = False
        self.offset += end
        for raw in chunk[start:end].splitlines():
            self._take(raw, seen_at)
        return end < len(chunk)

    def _take(self, raw: bytes, seen_at: float) -> None:
        """Buffer one line as an event, or count it as malformed."""
        if len(raw) > self._max_line:
            self.counts["malformed"] += 1
            return
        event = parse_event(raw.decode("utf-8", "replace"), seen_at=seen_at)
        if event is None:
            self.counts["malformed"] += 1
            return
        if len(self._buffer) == self._buffer.maxlen:
            self.counts["overflow"] += 1
        self._buffer.append(event)
        self.counts["events"] += 1

    def claim(self, events: cabc.Iterable[KacheEvent]) -> None:
        """Remove events a request has consumed."""
        for event in events:
            if event in self._buffer:
                self._buffer.remove(event)

    def prune_before(self, moment: float) -> None:
        """Drop events older than ``moment``, counting each as unclaimed."""
        while self._buffer and self._buffer[0].at < moment:
            self._buffer.popleft()
            self.counts["unclaimed"] += 1
