"""Filesystem cursor and rotation accounting for one event tail."""

import stat
import typing as typ

if typ.TYPE_CHECKING:
    import os
    from pathlib import Path

    from buildlimits.kache_file import FileReader


class TailCursor:
    """Read snapshots without mutating cursor state, then apply transitions."""

    def __init__(self, path: Path, reader: FileReader, counts: dict[str, int]) -> None:
        """Bind explicit filesystem operations and the shared counter record."""
        self._path = path
        self._reader = reader
        self.counts = counts
        self._offset = 0
        self._identity: tuple[int, int] | None = None
        self.max_read = 1 << 20

    @property
    def offset(self) -> int:
        """The consumed byte position, changed only by cursor commands."""
        return self._offset

    def advance(self, count: int) -> None:
        """Commit the next count consumed bytes after framing.

        For example, a complete line advances the cursor past its newline.
        """
        self._offset += count

    def anchor(self) -> None:
        """Anchor the current end before any writer is admitted."""
        status = self._reader.stat(self._path)
        self._identity = (status.st_dev, status.st_ino)
        self._offset = status.st_size

    def read_snapshot(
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
            read_offset = (
                0
                if self._identity is None or self._is_replaced(status)
                else self.offset
            )
            self._reader.seek(descriptor, read_offset)
            chunk = self._reader.read(descriptor, self.max_read)
            path_status = self._reader.stat(self._path)
            return status, path_status, chunk

    def follow(self, status: os.stat_result, *, force_resync: bool = False) -> None:
        """Rewind when identity changes or an observed truncation invalidates it."""
        if self._identity is None:
            self._offset = 0
        elif force_resync or self._is_replaced(status):
            self.counts["resyncs"] += 1
            self._offset = 0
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
