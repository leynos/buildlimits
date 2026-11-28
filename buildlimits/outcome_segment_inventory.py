"""Read-only inventory of the sealed and archived outcome segments.

Every function here is content-free: it lists regular files and trusts a
validated sidecar rather than decompressing an archive. The writer and the
archiver own mutation, so a scan can never change the store it observes. The
filesystem walk that produces the entries lives in
``buildlimits.outcome_segment_scan``; this module adds the cross-segment view
and the gap and integrity flags a report shows.
"""

import dataclasses as dc
import typing as typ

from buildlimits.outcome_active_history import ActiveHistory
from buildlimits.outcome_archive_active import active_history
from buildlimits.outcome_sealed_scan import scan_sealed
from buildlimits.outcome_segment_gaps import retained_gaps
from buildlimits.outcome_segment_removed import removed_sequences
from buildlimits.outcome_segment_scan import (
    SegmentEntry,
    regular_files,
    scan_archived,
)
from buildlimits.outcome_segment_sidecar import metadata_fields

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt

    from buildlimits.outcome_segments import SegmentLayout

__all__ = [
    "Inventory",
    "SegmentEntry",
    "read_inventory",
    "settled_snapshot",
]

# Final-report readings retried when the writer moves a source out of the
# active file between the inventory and active scans. Three readings cover a
# seal on each attempt without making the report wait indefinitely.
_SNAPSHOT_ATTEMPTS = 3


@dc.dataclass(frozen=True, slots=True)
class Inventory:
    """A read-only, sequence-ordered view of closed history.

    Attributes
    ----------
    sealed : tuple[SegmentEntry, ...]
        Sealed but unarchived segments.
    archived : tuple[SegmentEntry, ...]
        Published XZ archives.
    gaps : tuple[int, ...]
        Missing sequences at or above the retention floor, oldest first.
    gaps_truncated : bool
        Whether more sequences are missing than ``gaps`` reports.
    quarantined_files : int
        Regular files the quarantine directory holds. A quarantine name is
        built from the moved file's own name, its fault reason and a random
        token, so it does not reliably carry a sequence; the count is the
        evidence the scan can measure.
    missing_sidecars : tuple[int, ...]
        Archives with no sidecar.
    corrupt_sidecars : tuple[int, ...]
        Archives whose sidecar cannot be trusted.
    orphan_sidecars : tuple[int, ...]
        Sidecars with no archive.
    sealed_replacing : tuple[int, ...]
        Sequences whose in-place sealed rewrite has not recorded its metadata.
        A marked source's metadata is withheld from this inventory, so these
        sequences are the ones a repair step has to settle.
    retention_floor : int | None
        Lowest sequence intentionally retained, when recorded.
    """

    sealed: tuple[SegmentEntry, ...] = ()
    archived: tuple[SegmentEntry, ...] = ()
    gaps: tuple[int, ...] = ()
    gaps_truncated: bool = False
    quarantined_files: int = 0
    missing_sidecars: tuple[int, ...] = ()
    corrupt_sidecars: tuple[int, ...] = ()
    orphan_sidecars: tuple[int, ...] = ()
    sealed_replacing: tuple[int, ...] = ()
    retention_floor: int | None = None

    @property
    def effective(self) -> tuple[SegmentEntry, ...]:
        """One entry per sequence, preferring a sealed source.

        A sealed source that still exists beside its archive is the authority:
        publication may have crashed before the source was removed, and reading
        the source avoids trusting an archive that was never reconciled.

        Returns
        -------
        tuple[SegmentEntry, ...]
            Entries in ascending sequence order.
        """
        sealed_sequences = {entry.sequence for entry in self.sealed}
        archived = (
            entry for entry in self.archived if entry.sequence not in sealed_sequences
        )
        merged = [*self.sealed, *archived]
        return tuple(sorted(merged, key=lambda entry: entry.sequence))

    @property
    def highest_sequence(self) -> int | None:
        """The highest closed sequence, if any.

        Returns
        -------
        int | None
            The highest sequence, or None when no closed segment exists.
        """
        sequences = [entry.sequence for entry in self.effective]
        return max(sequences) if sequences else None

    @property
    def sealed_bytes(self) -> int:
        """Uncompressed bytes still awaiting archival.

        Returns
        -------
        int
            Summed sealed file sizes.
        """
        return sum(entry.physical_bytes for entry in self.sealed)

    @property
    def archived_logical_bytes(self) -> int:
        """Logical bytes represented by published archives.

        Returns
        -------
        int
            Summed sidecar logical sizes, falling back to physical size when
            metadata is missing.
        """
        return sum(entry.logical_bytes for entry in self.archived)


def read_inventory(
    layout: SegmentLayout, *, retention_floor: int | None = None
) -> Inventory:
    """Scan closed history without reading segment content.

    Parameters
    ----------
    layout : SegmentLayout
        The layout to scan.
    retention_floor : int | None
        Lowest intentionally retained sequence; sequences below it are not
        reported as gaps.

    Returns
    -------
    Inventory
        Entries in sequence order plus the integrity flags a report shows.

    Notes
    -----
    An unlistable sealed, archive or quarantine directory propagates
    ``OSError`` rather than reporting an empty one: a count that was never
    measured must not read as a measured zero.
    """
    sealed, sealed_meta, replacing = scan_sealed(layout.sealed_dir)
    archived, missing, corrupt, orphans = scan_archived(layout.archive_dir)
    with_meta = _with_sealed_metadata(sealed, sealed_meta)
    gaps, gaps_truncated = retained_gaps(
        with_meta,
        archived,
        retention_floor,
        removed_sequences(layout.archive_dir),
    )
    return Inventory(
        sealed=with_meta,
        archived=tuple(sorted(archived, key=lambda entry: entry.sequence)),
        gaps=gaps,
        gaps_truncated=gaps_truncated,
        quarantined_files=len(regular_files(layout.quarantine_dir)),
        missing_sidecars=missing,
        corrupt_sidecars=corrupt,
        orphan_sidecars=orphans,
        sealed_replacing=replacing,
        retention_floor=retention_floor,
    )


def _with_sealed_metadata(
    sealed: list[SegmentEntry], sealed_meta: dict[int, dict[str, object]]
) -> tuple[SegmentEntry, ...]:
    """Attach each sealed source's writer metadata and order the entries.

    Returns
    -------
    tuple[SegmentEntry, ...]
        The entries in ascending sequence order, each carrying the metadata
        its own sidecar supplied.
    """
    entries = tuple(sorted(sealed, key=lambda entry: entry.sequence))
    return tuple(
        dc.replace(entry, **metadata_fields(sealed_meta[entry.sequence]))
        if entry.sequence in sealed_meta
        else entry
        for entry in entries
    )


def settled_snapshot(
    layout: SegmentLayout,
    floor: int | None,
    *,
    cutoff: dt.datetime | None = None,
    on_retry: cabc.Callable[[str, int, str], None] | None = None,
) -> tuple[Inventory, ActiveHistory, bool]:
    """Read one inventory and active version for a plan or a report.

    A seal between the inventory scan and the active-file read moves rows out
    of the active file into a source the scan does not list, so the pair would
    describe neither copy. Reading the inventory again after the active file
    detects that move; the snapshot is accepted only when the two scans agree.
    A seal after the second scan is harmless, because the active read and the
    inventory then describe the store as it stood at that read.

    Parameters
    ----------
    layout : SegmentLayout
        The store's segment layout.
    floor : int | None
        The retention floor the inventory scan reports gaps from, or None when
        the store has recorded none.
    cutoff : datetime | None
        The age cutoff to measure the active rows against, or None to count
        the whole file. The returned history carries both figures either way.
    on_retry : Callable[[str, int, str], None] | None
        Receives each retried read's operation, attempt and category.

    Returns
    -------
    tuple[Inventory, ActiveHistory, bool]
        The last inventory and active readings, and whether they describe one
        version of the store. A writer that keeps sealing across every attempt
        leaves the caller to report an unsettled result so the timer retries.
    """
    inventory = read_inventory(layout, retention_floor=floor)
    active = ActiveHistory()
    for attempt in range(_SNAPSHOT_ATTEMPTS):
        active = active_history(layout.active, cutoff=cutoff, on_retry=on_retry)
        after = read_inventory(layout, retention_floor=floor)
        if after == inventory:
            return inventory, active, True
        inventory = after
        if on_retry is not None:
            on_retry("snapshot", attempt + 1, "inventory_changed")
    return inventory, active, False
