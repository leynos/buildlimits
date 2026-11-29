"""The durable record that retention removed one sequence.

The record exists so a crash between an unlink and the retention floor write
does not turn an intentional removal into a permanent gap. These tests pin
that it is durable before the unlink, that a recorded floor clears it, and
that a marker cannot excuse a sequence the store still holds.
"""

import datetime as dt
import errno
import os
import typing as typ
from pathlib import Path

import pytest
from outcome_archive_helpers import refuse_removal_without_unlinking
from outcome_test_helpers import records_at
from segment_test_helpers import document, store_layout, write_private

from buildlimits import outcome_archive_state, outcome_segment_removed
from buildlimits.outcome_archive_fs import ensure_private_directory
from buildlimits.outcome_archive_run import RunOutcome
from buildlimits.outcome_segment_inventory import read_inventory
from buildlimits.outcome_segment_removed import (
    clear_covered,
    clear_restored,
    record_removal,
    removed_sequences,
    withdraw_removal,
)
from buildlimits.outcome_segment_state import RetentionFloor
from buildlimits.outcome_segments import (
    archive_name,
    cancelled_removal_name,
    removed_marker_name,
    segment_name,
)

if typ.TYPE_CHECKING:
    from buildlimits.outcome_segments import SegmentLayout

NOW = dt.datetime(2026, 11, 19, tzinfo=dt.UTC)


def _private_archive(root: Path) -> SegmentLayout:
    """Return one store layout whose archive directory exists and is private.

    Returns
    -------
    SegmentLayout
        The layout a marker is written into.
    """
    files = store_layout(root)
    ensure_private_directory(files.archive_dir)
    return files


def _sealed_source(root: Path, sequence: int) -> SegmentLayout:
    """Write one sealed source and return the layout it lives under.

    Returns
    -------
    SegmentLayout
        The store layout the source belongs to.
    """
    files = _private_archive(root)
    ensure_private_directory(files.sealed_dir)
    write_private(
        files.sealed_dir / segment_name(sequence),
        document(records_at(NOW, 1)),
    )
    return files


def _recomputed_floor(files: SegmentLayout) -> int:
    """Return the floor a run with no actions of its own would record.

    Returns
    -------
    int
        The floor derived from the store's inventory and removal markers.
    """
    return outcome_archive_state.retention_floor(
        read_inventory(files, retention_floor=1),
        RetentionFloor(sequence=1, state="recorded"),
        RunOutcome(),
        removed_sequences(files.archive_dir),
    )


def _marked_archive(
    root: Path, monkeypatch: pytest.MonkeyPatch, sequence: int = 1
) -> SegmentLayout:
    """Write one marker and make its unlink fail.

    Returns
    -------
    SegmentLayout
        The layout whose marker cannot be unlinked.
    """
    files = _private_archive(root)
    record_removal(files.archive_dir, sequence)
    monkeypatch.setattr(
        outcome_segment_removed,
        "remove_private_files",
        refuse_removal_without_unlinking,
    )
    return files


def test_a_recorded_removal_is_durable_before_any_floor_is_written(
    tmp_path: Path,
) -> None:
    """The marker survives on its own, naming only the sequence."""
    files = _private_archive(tmp_path)

    record_removal(files.archive_dir, 3)

    assert removed_sequences(files.archive_dir) == frozenset({3}), (
        "the marker names the removed sequence"
    )
    assert (files.archive_dir / removed_marker_name(3)).exists(), (
        "the record is a file, so it outlives the process"
    )
    assert not files.retention_file.exists(), "no floor was written yet"


def test_a_recorded_removal_keeps_its_sequence_from_being_a_gap(
    tmp_path: Path,
) -> None:
    """An intentional removal is not missing history."""
    files = _sealed_source(tmp_path, 2)
    record_removal(files.archive_dir, 1)

    inventory = read_inventory(files, retention_floor=1)

    assert not inventory.gaps, "the recorded removal explains the absence"


def test_a_marker_for_a_present_sequence_does_not_advance_the_floor(
    tmp_path: Path,
) -> None:
    """A failed unlink leaves a marker that must not excuse a gap."""
    files = _sealed_source(tmp_path, 1)
    _sealed_source(tmp_path, 2)
    record_removal(files.archive_dir, 1)

    assert _recomputed_floor(files) == 1, "the held sequence is not removed"


def test_a_completed_run_clears_only_the_markers_a_floor_explains(
    tmp_path: Path,
) -> None:
    """Markers at or above the floor still stand for unreported removals."""
    files = _private_archive(tmp_path)
    for sequence in (1, 2, 4):
        record_removal(files.archive_dir, sequence)

    clear_covered(files.archive_dir, 2)

    assert removed_sequences(files.archive_dir) == frozenset({2, 4}), (
        "the marker at the floor is kept, because the floor does not cover it"
    )


def test_clearing_a_missing_directory_does_nothing(tmp_path: Path) -> None:
    """A store that never wrote a marker has none to clear or withdraw."""
    files = store_layout(tmp_path)

    clear_covered(files.archive_dir, 2)
    withdraw_removal(files.archive_dir, 2)

    assert removed_sequences(files.archive_dir) == frozenset(), (
        "an absent archive directory holds no markers"
    )


def test_a_temporary_beside_the_markers_is_not_a_removal(tmp_path: Path) -> None:
    """Only a name this code writes is evidence of an intentional removal."""
    files = _private_archive(tmp_path)
    (files.archive_dir / f"{removed_marker_name(6)}.tmp").write_text(
        "{}", encoding="utf-8"
    )

    assert removed_sequences(files.archive_dir) == frozenset(), (
        "a temporary's name is not a marker"
    )


def test_a_run_outcome_without_deletions_leaves_the_floor_alone(
    tmp_path: Path,
) -> None:
    """A run that removed nothing derives the floor it recorded."""
    files = _private_archive(tmp_path)

    assert _recomputed_floor(files) == 1, "no deletion and no marker advance it"


@pytest.mark.parametrize("survivor", ["source", "archive"])
def test_a_marker_whose_sequence_survived_is_withdrawn(
    tmp_path: Path, survivor: str
) -> None:
    """A failed unlink must not leave a marker that explains a later loss."""
    files = _private_archive(tmp_path)
    if survivor == "source":
        _sealed_source(tmp_path, 1)
    else:
        write_private(files.archive_dir / archive_name(1), b"not read by this test")
    record_removal(files.archive_dir, 1)

    clear_restored(files)

    assert removed_sequences(files.archive_dir) == frozenset(), (
        f"the present {survivor} withdraws its marker"
    )


def test_a_marker_for_an_absent_sequence_survives_reconciliation(
    tmp_path: Path,
) -> None:
    """The marker is the only record of a removal that completed."""
    files = _private_archive(tmp_path)
    record_removal(files.archive_dir, 3)

    clear_restored(files)

    assert removed_sequences(files.archive_dir) == frozenset({3}), (
        "an absent sequence keeps the record of its removal"
    )


def test_a_marker_that_cannot_be_unlinked_is_cancelled_instead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancellation record makes a marker inert when its unlink fails.

    The source is then lost for another reason; the leftover marker must not
    turn that loss into an intentional removal.
    """
    files = _sealed_source(tmp_path, 1)
    _sealed_source(tmp_path, 2)
    record_removal(files.archive_dir, 1)
    monkeypatch.setattr(
        outcome_segment_removed,
        "remove_private_files",
        refuse_removal_without_unlinking,
    )

    withdraw_removal(files.archive_dir, 1)

    assert removed_sequences(files.archive_dir) == frozenset(), (
        "the cancellation record makes the leftover marker inert"
    )
    (files.sealed_dir / segment_name(1)).unlink()
    inventory = read_inventory(files, retention_floor=1)
    assert 1 in inventory.gaps, "the later loss is reported as a gap"


def test_a_withdrawal_that_cannot_be_recorded_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both routes failing surfaces the fault instead of hiding it."""
    files = _private_archive(tmp_path)
    record_removal(files.archive_dir, 1)
    monkeypatch.setattr(
        outcome_segment_removed,
        "remove_private_files",
        refuse_removal_without_unlinking,
    )
    monkeypatch.setattr(
        outcome_segment_removed, "atomic_write_json", refuse_removal_without_unlinking
    )

    with pytest.raises(OSError, match="injected removal failure"):
        withdraw_removal(files.archive_dir, 1)


def test_a_cancelled_record_below_the_floor_is_removed_with_its_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cleanup selects by sequence, not by the marker's still-valid meaning.

    ``removed_sequences`` omits a cancelled sequence, so a cleanup that asked
    it which records to retire would leave both records behind for ever.
    """
    files = _marked_archive(tmp_path, monkeypatch)
    withdraw_removal(files.archive_dir, 1)
    assert (files.archive_dir / cancelled_removal_name(1)).exists(), (
        "the cancellation record was written"
    )
    assert (files.archive_dir / removed_marker_name(1)).exists(), (
        "the marker survived its failed unlink"
    )
    monkeypatch.undo()

    clear_covered(files.archive_dir, 2)

    assert removed_sequences(files.archive_dir) == frozenset(), "the marker is gone"
    assert not (files.archive_dir / cancelled_removal_name(1)).exists(), (
        "the cancellation record is retired with its marker"
    )


def test_cleanup_propagates_a_removal_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record the run cannot retire is a maintenance fault, not silence."""
    files = _marked_archive(tmp_path, monkeypatch)

    with pytest.raises(OSError, match="injected removal failure"):
        clear_covered(files.archive_dir, 2)


def test_an_uninspectable_sequence_keeps_its_marker_and_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stat failure is unknown, not an absent source."""
    files = _sealed_source(tmp_path, 1)
    record_removal(files.archive_dir, 1)
    source = files.sealed_dir / segment_name(1)
    real_stat = Path.stat
    is_hidden = False

    def refuse_to_inspect(
        self: Path, *, follow_symlinks: bool = True
    ) -> os.stat_result:
        """Refuse the source's own lookup while the fault is in force."""
        if is_hidden and self == source:
            raise PermissionError(errno.EACCES, "the entry cannot be inspected")
        return real_stat(self, follow_symlinks=follow_symlinks)

    def hide() -> None:
        """Hide the source from the reconciliation's lookup."""
        nonlocal is_hidden
        is_hidden = True

    original = outcome_segment_removed.removed_sequences
    monkeypatch.setattr(Path, "stat", refuse_to_inspect)
    monkeypatch.setattr(
        outcome_segment_removed,
        "removed_sequences",
        lambda directory: (hide(), original(directory))[1],
    )

    with pytest.raises(OSError, match="could not be inspected"):
        clear_restored(files)

    assert (files.archive_dir / removed_marker_name(1)).exists(), (
        "an unknown sequence keeps the record for the next run"
    )


def test_a_removal_after_a_cancellation_is_recorded_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancellation only voids the marker it answered, not later removals."""
    files = _marked_archive(tmp_path, monkeypatch)
    withdraw_removal(files.archive_dir, 1)
    assert removed_sequences(files.archive_dir) == frozenset(), (
        "the first marker is inert"
    )
    monkeypatch.undo()

    record_removal(files.archive_dir, 1)

    assert removed_sequences(files.archive_dir) == frozenset({1}), (
        "the later removal is reported"
    )
    (files.sealed_dir / segment_name(1)).unlink(missing_ok=True)
    inventory = read_inventory(files, retention_floor=1)
    floor = _recomputed_floor(files)
    assert 1 not in inventory.gaps, "the marker explains the absence"
    assert floor == 2, "the floor treats the sequence as removed on purpose"
