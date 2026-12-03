"""Durable evidence that retention removed one sequence on purpose.

The retention floor is installed once a run has completed, so a process that
stops between an unlink and that write would leave no record of why the
sequence went away. Publishing the record must therefore be atomic with the
removal itself: the segment's file is renamed to the record's name, so the
live name disappears exactly when the evidence appears.

That atomic step is what makes recovery safe. A record can never describe a
sequence the store still holds, because a failed rename leaves the file where
it was and publishes nothing. There is no withdrawal step that could fail and
leave a trusted record behind: the failing case has no record to leave. A
record that survives a crash is enough for the next firing to read the absence
as intentional until the recorded floor retires it.
"""

import contextlib
import errno
import os
import re
import typing as typ

from buildlimits.outcome_archive_dirs import open_private_chain_when_present
from buildlimits.outcome_archive_fs import remove_private_files
from buildlimits.outcome_segments import (
    archive_name,
    removed_marker_name,
    segment_name,
)

if typ.TYPE_CHECKING:
    from pathlib import Path

    from buildlimits.outcome_segments import SegmentLayout

_REMOVED_RE = re.compile(r"^segment-(\d{12})\.jsonl\.removed$")

type HeldState = typ.Literal["held", "absent", "unknown"]

__all__ = [
    "clear_covered",
    "reconcile_removals",
    "record_removal",
    "removed_sequences",
]


def record_removal(directory: Path, sequence: int, source: Path) -> None:
    """Move one sequence's file into its durable removal record.

    The rename is the removal and the record in one atomic step. A rename
    that fails leaves the sequence where it was and publishes nothing, so no
    record exists to excuse a later loss of it. The record is truncated
    afterwards, because its existence is the evidence and the removal exists
    to reclaim the segment's bytes.

    Parameters
    ----------
    directory : Path
        The private archive directory the record is published in.
    sequence : int
        The sequence retention is removing.
    source : Path
        The segment file the removal takes out of the live names.

    Notes
    -----
    A directory that cannot be validated or a rename that fails propagates as
    `OSError`: the source stays where it was and no record is published. A
    sync or truncation failure after the rename also propagates, but the
    record already explains the removal; the record keeps its full bytes
    until a floor retires it, and the caller's companion cleanup is retried
    by the next firing.
    """
    target = removed_marker_name(sequence)
    source_descriptor = _open_directory(source.parent)
    try:
        archive_descriptor = _open_directory(directory)
        try:
            _move(
                source.name,
                target,
                source_dir=source_descriptor,
                target_dir=archive_descriptor,
            )
            _sync(source_descriptor)
            _sync(archive_descriptor)
            _release_record_space(archive_descriptor, target)
        finally:
            os.close(archive_descriptor)
    finally:
        os.close(source_descriptor)


def _move(source: str, target: str, *, source_dir: int, target_dir: int) -> None:
    """Rename one live segment name to its record name inside validated dirs.

    Notes
    -----
    A rename that fails, such as one between two filesystems, propagates as
    `OSError`. The source stays in place and no record is published.
    """
    os.rename(source, target, src_dir_fd=source_dir, dst_dir_fd=target_dir)


def _sync(descriptor: int) -> None:
    """Make one directory's rename durable.

    Notes
    -----
    A failure propagates as `OSError`. The record already exists and still
    explains the removal; its bytes are retired by the next floor.
    """
    os.fsync(descriptor)


def _open_directory(path: Path) -> int:
    """Open one validated directory the rename works through.

    Returns
    -------
    int
        The directory descriptor, which the caller must close.

    Raises
    ------
    OSError
        If the directory is absent. A rename that cannot name both sides
        publishes nothing, so the caller reports the failed removal.
    """
    descriptor = open_private_chain_when_present(path)
    if descriptor is None:
        msg = "a removal record needs its source and archive directories"
        raise OSError(errno.ENOENT, msg)
    return descriptor


def _release_record_space(directory: int, name: str) -> None:
    """Truncate a record so the removal reclaims the segment's bytes.

    The record's existence is the evidence, never its content, so a record
    that cannot be truncated remains valid and is retired by the next floor.
    The open refuses to follow a link, and a failure is left for that later
    retirement rather than turning a completed removal into a fault.

    Parameters
    ----------
    directory : int
        The archive directory's open descriptor.
    name : str
        The record's name inside that directory.
    """
    try:
        descriptor = os.open(
            name, os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory
        )
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            os.ftruncate(descriptor, 0)
    finally:
        os.close(descriptor)


def removed_sequences(directory: Path) -> frozenset[int]:
    """Return the sequences whose removal a record proves.

    Parameters
    ----------
    directory : Path
        The private archive directory to scan, which may not exist yet.

    Returns
    -------
    frozenset[int]
        The sequences retention removed, whoever performed the removal.

    Notes
    -----
    A directory that cannot be listed propagates ``OSError``: reporting no
    records for an unreadable store would turn its removals into gaps.
    """
    return frozenset(sequence for sequence, _name in _records(directory))


def clear_covered(directory: Path, floor: int) -> None:
    """Remove the records a recorded floor already explains.

    A record is only needed until a floor records the removal; afterwards the
    floor itself says the sequence was removed on purpose.

    Parameters
    ----------
    directory : Path
        The private archive directory holding the records.
    floor : int
        The recorded floor. Records below it are removed.

    Notes
    -----
    A listing or removal failure propagates as `OSError`; the caller records it
    as a maintenance fault instead of leaving the store's records unexplained.
    """
    covered = [name for sequence, name in _records(directory) if sequence < floor]
    if covered:
        remove_private_files(directory, covered)


def _records(directory: Path) -> list[tuple[int, str]]:
    """List every removal record by sequence.

    Returns
    -------
    list[tuple[int, str]]
        One ``(sequence, name)`` pair per record, in name order.
    """
    descriptor = open_private_chain_when_present(directory)
    if descriptor is None:
        return []
    records: list[tuple[int, str]] = []
    try:
        with os.scandir(descriptor) as iterator:
            for entry in iterator:
                match = _REMOVED_RE.fullmatch(entry.name)
                if match is not None:
                    records.append((int(match.group(1)), entry.name))
    finally:
        os.close(descriptor)
    return sorted(records)


def reconcile_removals(layout: SegmentLayout) -> None:
    """Refuse a removal record whose sequence the store still holds.

    A record published by the rename protocol cannot coexist with its
    sequence: the rename moves the file out of the live names at the same
    instant the record appears. A record that does coexist with a live copy
    therefore contradicts the store. Trusting it could excuse a later loss of
    that copy, and withdrawing it would discard the record of a real removal,
    so the run reports the contradiction and leaves the store untouched.

    Parameters
    ----------
    layout : SegmentLayout
        The store whose records are reconciled.

    Raises
    ------
    OSError
        If the records cannot be listed, a sequence cannot be inspected, or a
        sequence a record names is still held. The run reports the fault
        rather than reading a loss as an intentional removal.
    """
    for sequence in sorted(removed_sequences(layout.archive_dir)):
        states = (
            _held_state(layout.sealed_dir / segment_name(sequence)),
            _held_state(layout.archive_dir / archive_name(sequence)),
        )
        if "held" in states:
            msg = "a removal record outlived the sequence it names"
            raise OSError(errno.EIO, msg)
        if "unknown" in states:
            # The record cannot be trusted either way: the sequence's own
            # names could not be inspected, so a later loss could be excused.
            msg = "a removal record's sequence could not be inspected"
            raise OSError(errno.EIO, msg)


def _held_state(path: Path) -> HeldState:
    """Return whether one file is held, absent or unreadable.

    ``Path.exists`` answers ``False`` for every ``OSError``, so an entry the
    process may not inspect must not be mistaken for an absent one.

    Returns
    -------
    HeldState
        ``held`` when the file's metadata was read, ``absent`` when the lookup
        proved there is no file, and ``unknown`` for any other failure.
    """
    try:
        path.stat()
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unknown"
    return "held"
