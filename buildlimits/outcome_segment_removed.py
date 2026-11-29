"""Durable evidence that retention removed one sequence on purpose.

The retention floor is installed once a run has completed, so a process that
stops between an unlink and that write leaves no record of why the sequence
went away. A removal marker is published before the unlink and cleared once a
floor covers it, so the gap scan and the next run's floor can both read the
deletion from the store itself.

A marker names a sequence, not the bytes that used to be there, so it stays
small however large the removed segment was. A marker whose sequence is still
present proves nothing: the unlink may have been the step that failed, and the
floor derivation ignores it.
"""

import errno
import os
import re
import typing as typ

from buildlimits.outcome_archive_dirs import open_private_chain_when_present
from buildlimits.outcome_archive_fs import (
    atomic_write_json,
    is_proven_absent,
    remove_private_files,
)
from buildlimits.outcome_segments import (
    archive_name,
    cancelled_removal_name,
    removed_marker_name,
    segment_name,
)

if typ.TYPE_CHECKING:
    from pathlib import Path

    from buildlimits.outcome_segments import SegmentLayout

_REMOVED_RE = re.compile(r"^segment-(\d{12})\.jsonl\.removed$")
_CANCELLED_RE = re.compile(r"^segment-(\d{12})\.jsonl\.removed\.cancelled$")

type HeldState = typ.Literal["held", "absent", "unknown"]

__all__ = [
    "clear_covered",
    "clear_restored",
    "record_removal",
    "removed_sequences",
    "withdraw_if_survived",
    "withdraw_removal",
]


def record_removal(directory: Path, sequence: int) -> None:
    """Publish the record that retention is removing one sequence.

    The marker is durable before any file is unlinked, so a process that stops
    at any later point leaves an intent the next firing can read.

    Parameters
    ----------
    directory : Path
        The private archive directory the marker lives in.
    sequence : int
        The sequence retention is removing.

    Raises
    ------
    OSError
        If the marker cannot be written, or a cancellation record left by an
        earlier failed withdrawal cannot be removed. The caller must not unlink
        before this succeeds, so the fault stops the removal rather than
        losing the record.
    """
    atomic_write_json(
        directory / removed_marker_name(sequence),
        {"schema": 1, "sequence": sequence},
    )
    try:
        # A cancellation left by an earlier failed withdrawal would make this
        # new marker inert, so it is removed once the marker is durable. A
        # failure to remove it propagates: the marker would not be trusted.
        remove_private_files(directory, [cancelled_removal_name(sequence)])
    except OSError as error:
        msg = "a superseded cancellation record could not be removed"
        raise OSError(errno.EIO, msg) from error


def removed_sequences(directory: Path) -> frozenset[int]:
    """Return the sequences a removal marker names.

    Parameters
    ----------
    directory : Path
        The private archive directory to scan, which may not exist yet.

    Returns
    -------
    frozenset[int]
        The sequences retention recorded as removed, whoever removed them.

    Notes
    -----
    A directory that cannot be listed propagates ``OSError``: reporting no
    markers for an unreadable store would turn its removals into gaps.
    """
    descriptor = open_private_chain_when_present(directory)
    if descriptor is None:
        return frozenset()
    sequences: set[int] = set()
    cancelled: set[int] = set()
    try:
        with os.scandir(descriptor) as iterator:
            for entry in iterator:
                if match := _REMOVED_RE.fullmatch(entry.name):
                    sequences.add(int(match.group(1)))
                elif match := _CANCELLED_RE.fullmatch(entry.name):
                    cancelled.add(int(match.group(1)))
    finally:
        os.close(descriptor)
    # A cancellation record makes its marker inert even when the marker could
    # not be unlinked, so the sequence is never recorded as intentionally
    # removed on the strength of a withdrawal that did not complete.
    return frozenset(sequences - cancelled)


def clear_covered(directory: Path, floor: int) -> None:
    """Remove the records a recorded floor already explains.

    A marker is only needed until a floor records the deletion; afterwards the
    floor itself says the sequence was removed on purpose. Both forms are
    selected by name, because a cancellation record makes its marker inert but
    must still be retired with it. The selection is by sequence below the
    floor rather than by ``removed_sequences``, which deliberately omits a
    cancelled sequence and would leave its records behind.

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
    """List every removal marker and cancellation record by sequence.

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
                match = _REMOVED_RE.fullmatch(entry.name) or _CANCELLED_RE.fullmatch(
                    entry.name
                )
                if match is not None:
                    records.append((int(match.group(1)), entry.name))
    finally:
        os.close(descriptor)
    return sorted(records)


def withdraw_removal(directory: Path, sequence: int) -> None:
    """Withdraw one removal marker whose unlink did not happen.

    A marker published before a failed unlink must not outlive the failure: it
    would explain a later loss of a sequence the store still holds. Removing
    the marker is the direct route; when that fails, a cancellation record is
    written so the leftover marker is inert. A failure of both routes
    propagates, and the maintenance run reports it rather than leaving a
    marker that could excuse a loss.

    Parameters
    ----------
    directory : Path
        The private archive directory the marker lives in.
    sequence : int
        The sequence whose removal did not complete.

    Notes
    -----
    `OSError` propagates from the cancellation write when neither route
    succeeds; the maintenance run then reports the fault.
    """
    try:
        remove_private_files(directory, [removed_marker_name(sequence)])
    except OSError:
        atomic_write_json(
            directory / cancelled_removal_name(sequence),
            {"schema": 1, "sequence": sequence},
        )


def withdraw_if_survived(directory: Path, sequence: int, path: Path) -> None:
    """Withdraw a marker when the entry survived the unlink that failed.

    An entry the fault removed is proven absent, so its marker stays and the
    deletion is still recorded. An entry that is still there, or whose
    presence cannot be proven either way, withdraws the marker: a surviving
    sequence must not be excused by the record of a removal that did not
    happen.

    Parameters
    ----------
    directory : Path
        The private archive directory the marker lives in.
    sequence : int
        The sequence whose removal failed.
    path : Path
        The entry the removal was unlinking.
    """
    if not is_proven_absent(path):
        withdraw_removal(directory, sequence)


def clear_restored(layout: SegmentLayout) -> None:
    """Withdraw the markers whose sequence the store still holds.

    A process can stop after publishing a marker and before its unlink, and a
    failed unlink leaves the same pair. The next maintenance run reconciles the
    two: a sequence that still has a sealed source or an archive was not
    removed, so its marker is withdrawn or cancelled and cannot explain a
    later loss.

    Parameters
    ----------
    layout : SegmentLayout
        The store whose markers are reconciled.

    Raises
    ------
    OSError
        If the records cannot be listed, a sequence's presence cannot be
        inspected, or a withdrawal cannot be recorded. The run reports the
        fault rather than trusting a marker it could not check.
    """
    for sequence in sorted(removed_sequences(layout.archive_dir)):
        states = (
            _held_state(layout.sealed_dir / segment_name(sequence)),
            _held_state(layout.archive_dir / archive_name(sequence)),
        )
        if "held" in states:
            withdraw_removal(layout.archive_dir, sequence)
        elif "unknown" in states:
            # The marker cannot be trusted either way: withdrawing it might
            # discard the record of a real removal, and keeping it might excuse
            # a loss. Report the fault and leave the store for the next run.
            msg = "a removal marker's sequence could not be inspected"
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
