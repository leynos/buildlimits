"""Filesystem boundary for bounded, nonblocking kache event reads."""

import contextlib
import os
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path


class FileReader(typ.Protocol):
    """Operations needed to anchor and read a regular event log."""

    def stat(self, path: Path) -> os.stat_result:
        """Read the identity and size of the path."""
        ...

    def open(self, path: Path) -> contextlib.AbstractContextManager[int]:
        """Own one nonblocking descriptor for the command."""
        ...

    def fstat(self, descriptor: int) -> os.stat_result:
        """Read the opened inode metadata."""
        ...

    def seek(self, descriptor: int, offset: int) -> None:
        """Seek to previously consumed bytes."""
        ...

    def read(self, descriptor: int, limit: int) -> bytes:
        """Read at most the configured byte limit."""
        ...


class OSFileReader:
    """Implement the event reader boundary using local filesystem calls."""

    @staticmethod
    def stat(path: Path) -> os.stat_result:
        """Read path metadata, for example to detect a replaced inode.

        Returns
        -------
        os.stat_result
            File identity and size.
        """
        return path.stat()

    @staticmethod
    @contextlib.contextmanager
    def open(path: Path) -> cabc.Generator[int]:
        """Own a nonblocking descriptor, closing it even when a read fails.

        Yields
        ------
        int
            The opened descriptor, closed on context exit.
        """
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            yield descriptor
        finally:
            os.close(descriptor)

    @staticmethod
    def fstat(descriptor: int) -> os.stat_result:
        """Read the opened inode identity.

        Returns
        -------
        os.stat_result
            File identity and size.
        """
        return os.fstat(descriptor)

    @staticmethod
    def seek(descriptor: int, offset: int) -> None:
        """Position the descriptor at the consumed byte offset."""
        os.lseek(descriptor, offset, os.SEEK_SET)

    @staticmethod
    def read(descriptor: int, limit: int) -> bytes:
        """Return at most limit bytes from the descriptor.

        Returns
        -------
        bytes
            The bounded snapshot bytes.
        """
        return os.read(descriptor, limit)
