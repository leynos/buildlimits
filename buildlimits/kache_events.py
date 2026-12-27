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
import datetime as dt
import json
import os
import re
import stat
import typing as typ

from buildlimits.kache_join import KacheEvent

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

MAX_READ_BYTES = 1 << 20
"""The most one refresh reads, so a flood cannot stall a request's end."""

MAX_LINE_BYTES = 1 << 16
"""The longest line accepted; a longer one is dropped whole."""

MAX_EVENTS = 4096
"""The most unclaimed events kept; the oldest is dropped past it."""

_UNMAPPED = "unmapped"
"""The result given when an event lacks a usable crate, result or time."""

_FRACTION = re.compile(r"(\.\d{6})\d+")

_COUNTS = (
    "events",
    "malformed",
    "resyncs",
    "overflow",
    "unclaimed",
    "read_errors",
)


def _epoch(text: object) -> float | None:
    """Read an RFC 3339 time, discarding nanoseconds Python cannot hold.

    Returns
    -------
    float | None
        Seconds since the epoch, or ``None`` when the text is not a time.
    """
    if not isinstance(text, str):
        return None
    try:
        return dt.datetime.fromisoformat(_FRACTION.sub(r"\1", text)).timestamp()
    except ValueError:
        return None


def _unmapped_without_name(
    document: dict[str, object], *, seen_at: float
) -> KacheEvent | None:
    """Keep an unnamed event-shaped record as unmapped evidence.

    Returns
    -------
    KacheEvent | None
        The unmapped event when the object has a result or timestamp, or
        ``None`` when it is not event-shaped.

    Examples
    --------
    >>> _unmapped_without_name({"result": "hit"}, seen_at=2.0).result
    'unmapped'
    >>> _unmapped_without_name({}, seen_at=2.0) is None
    True
    """
    if "ts" not in document and "result" not in document:
        return None
    moment = _epoch(document.get("ts"))
    return KacheEvent("", _UNMAPPED, seen_at if moment is None else moment, (), None)


def parse_event(line: str, *, seen_at: float = 0.0) -> KacheEvent | None:
    """Read one event-shaped JSON object, or ``None`` for a non-event line.

    An event without a crate name, or one that lacks a readable result or time,
    is kept with the result ``unmapped``. The join can then withhold a result
    without silently treating an observed event as if no event had arrived.

    Parameters
    ----------
    line : str
        One line of the log.
    seen_at : float
        The time to use when the event carries none.

    Returns
    -------
    KacheEvent | None
        The event, or ``None`` for an unjoinable line.

    Examples
    --------
    >>> line = '{"crate_name": "c", "result": "miss", "ts": "2026-01-01T00:00:00Z"}'
    >>> parse_event(line).result
    'miss'
    >>> parse_event("not json") is None
    True
    """
    try:
        document = json.loads(line)
    except ValueError:
        return None
    if not isinstance(document, dict):
        return None
    name = document.get("crate_name")
    if not isinstance(name, str) or not name:
        return _unmapped_without_name(document, seen_at=seen_at)
    result = document.get("result")
    moment = _epoch(document.get("ts"))
    paths = document.get("rebuilt_paths")
    key = document.get("cache_key")
    return KacheEvent(
        name,
        result if isinstance(result, str) and moment is not None else _UNMAPPED,
        seen_at if moment is None else moment,
        tuple(p for p in paths if isinstance(p, str))
        if isinstance(paths, list)
        else (),
        key if isinstance(key, str) else None,
    )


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
        try:
            status = path.stat()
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

    def read_new(self, *, seen_at: float = 0.0) -> None:
        """Read what has been appended since the last refresh, within bounds."""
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
        descriptor = os.open(self._path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            status = os.fstat(descriptor)
            if not stat.S_ISREG(status.st_mode):
                return None
            self._follow(status)
            os.lseek(descriptor, self.offset, os.SEEK_SET)
            chunk = os.read(descriptor, self._max_read)
            path_status = self._path.stat()
            return status, path_status, chunk
        finally:
            os.close(descriptor)

    def _follow(self, status: os.stat_result, *, force_resync: bool = False) -> None:
        """Rewind when identity changes or an observed truncation invalidates it."""
        if self._identity is None:
            self.offset = 0
        elif force_resync or self._is_replaced(status):
            self.counts["resyncs"] += 1
            self.offset = 0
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
            # No newline in a whole bounded read: past the cap it is garbage,
            # below it the writer simply has not finished the line.
            if len(chunk) >= self._max_line:
                self.counts["malformed"] += 1
                self.offset += len(chunk)
                return False
            return bool(chunk)
        self.offset += end
        for raw in chunk[:end].splitlines():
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
