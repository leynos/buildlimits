"""The durable record that retention removed one sequence.

Publishing the record is atomic with the removal: the segment's own file is
renamed to the record's name, so a record can never coexist with a live copy.
These tests pin the atomic step, the crash recovery it makes safe, and the
reconciliation that refuses a record contradicting the store.
"""

import datetime as dt
import errno
import os
import typing as typ
from pathlib import Path

import pytest
from outcome_archive_helpers import refuse, refuse_removal_without_unlinking
from outcome_test_helpers import records_at
from segment_test_helpers import document, store_layout, write_private

from buildlimits import outcome_archive_state, outcome_segment_removed
from buildlimits.outcome_archive_fs import ensure_private_directory
from buildlimits.outcome_archive_run import RunOutcome
from buildlimits.outcome_segment_inventory import read_inventory
from buildlimits.outcome_segment_removed import (
    clear_covered,
    reconcile_removals,
    record_removal,
    removed_sequences,
)
from buildlimits.outcome_segment_state import RetentionFloor
from buildlimits.outcome_segments import (
    archive_name,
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
        The layout a record is written into.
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


def _record_source(files: SegmentLayout, sequence: int) -> None:
    """Remove one sealed source the way retention does, keeping its record."""
    record_removal(
        files.archive_dir,
        sequence,
        files.sealed_dir / segment_name(sequence),
    )


def _recomputed_floor(files: SegmentLayout) -> int:
    """Return the floor a run with no actions of its own would record.

    Returns
    -------
    int
        The floor derived from the store's inventory and removal records.
    """
    return outcome_archive_state.retention_floor(
        read_inventory(files, retention_floor=1),
        RetentionFloor(sequence=1, state="recorded"),
        RunOutcome(),
        removed_sequences(files.archive_dir),
    )


def test_record_removal_moves_the_file_out_of_the_live_names(tmp_path: Path) -> None:
    """The rename removes the sequence and publishes its record at once."""
    files = _sealed_source(tmp_path, 1)

    _record_source(files, 1)

    assert not (files.sealed_dir / segment_name(1)).exists(), (
        "the source left the live names"
    )
    assert (files.archive_dir / removed_marker_name(1)).exists(), (
        "the record is durable on its own"
    )
    assert removed_sequences(files.archive_dir) == frozenset({1}), (
        "the record names the removed sequence"
    )
    assert not files.retention_file.exists(), "no floor was written yet"


def test_a_record_truncates_the_bytes_the_removal_reclaimed(tmp_path: Path) -> None:
    """The record's existence is the evidence; its content is not kept."""
    files = _sealed_source(tmp_path, 1)

    _record_source(files, 1)

    record = files.archive_dir / removed_marker_name(1)
    assert record.exists(), "the record exists"
    assert record.stat().st_size == 0, "the segment's bytes were reclaimed"


def test_a_recorded_removal_keeps_its_sequence_from_being_a_gap(
    tmp_path: Path,
) -> None:
    """An intentional removal is not missing history."""
    files = _sealed_source(tmp_path, 2)
    _sealed_source(tmp_path, 1)
    _record_source(files, 1)

    inventory = read_inventory(files, retention_floor=1)

    assert not inventory.gaps, "the recorded removal explains the absence"


def test_a_recorded_removal_advances_the_floor_before_it_is_written(
    tmp_path: Path,
) -> None:
    """A process that stops after the rename still leaves a real removal.

    The removal record is the segment's own file, renamed before the floor is
    written, so a restart reads the absence as intentional.
    """
    files = _sealed_source(tmp_path, 2)
    _sealed_source(tmp_path, 1)
    _record_source(files, 1)

    assert _recomputed_floor(files) == 2, "the removal advances the floor"
    assert removed_sequences(files.archive_dir) == frozenset({1}), (
        "the record survives until a floor retires it"
    )


def test_a_failed_removal_publishes_no_record_and_leaves_a_later_loss_as_a_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal whose rename fails cannot excuse a later loss.

    The rename is the removal and its evidence, so a failure leaves the
    sequence where it was and publishes nothing. There is no withdrawal step
    that could fail and leave a trusted record behind; deleting the surviving
    source afterwards must therefore be reported as a gap, and the floor must
    not advance past it.
    """
    files = _sealed_source(tmp_path, 1)
    _sealed_source(tmp_path, 2)
    with monkeypatch.context() as patched:
        patched.setattr(outcome_segment_removed, "_move", refuse)
        with pytest.raises(OSError, match="injected failure"):
            _record_source(files, 1)

    assert (files.sealed_dir / segment_name(1)).exists(), "the source survived"
    assert removed_sequences(files.archive_dir) == frozenset(), (
        "no record claims a removal that did not happen"
    )
    (files.sealed_dir / segment_name(1)).unlink()

    inventory = read_inventory(files, retention_floor=1)
    assert 1 in inventory.gaps, "the later loss is reported as a gap"
    assert _recomputed_floor(files) == 1, "the floor does not pass the gap"


def test_a_sync_failure_after_the_rename_keeps_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record already explains a removal whose sync failed."""
    files = _sealed_source(tmp_path, 1)
    monkeypatch.setattr(outcome_segment_removed, "_sync", refuse)

    with pytest.raises(OSError, match="injected failure"):
        _record_source(files, 1)

    assert not (files.sealed_dir / segment_name(1)).exists(), (
        "the rename removed the live name"
    )
    assert removed_sequences(files.archive_dir) == frozenset({1}), (
        "the record still explains the completed removal"
    )


def test_a_later_completed_removal_after_a_failed_one_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed removal leaves nothing to cancel when a real one follows."""
    files = _sealed_source(tmp_path, 1)
    _sealed_source(tmp_path, 2)
    with monkeypatch.context() as patched:
        patched.setattr(outcome_segment_removed, "_move", refuse)
        with pytest.raises(OSError, match="injected failure"):
            _record_source(files, 1)

    _record_source(files, 1)

    assert removed_sequences(files.archive_dir) == frozenset({1}), (
        "the completed removal is recorded"
    )
    assert not read_inventory(files, retention_floor=1).gaps, (
        "the sequence is not lost history"
    )
    assert _recomputed_floor(files) == 2, "the floor treats it as removed"

    clear_covered(files.archive_dir, 2)

    assert removed_sequences(files.archive_dir) == frozenset(), (
        "the recorded floor retires the record"
    )


def test_a_record_beside_a_live_copy_contradicts_the_store(tmp_path: Path) -> None:
    """A record for a sequence the store still holds is reported, not trusted."""
    files = _sealed_source(tmp_path, 1)
    write_private(files.archive_dir / removed_marker_name(1), b"")

    with pytest.raises(OSError, match="outlived the sequence"):
        reconcile_removals(files)


def test_an_uninspectable_sequence_keeps_its_record_and_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stat failure is unknown, not an absent source."""
    files = _sealed_source(tmp_path, 1)
    write_private(files.archive_dir / removed_marker_name(1), b"")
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
        reconcile_removals(files)

    assert (files.archive_dir / removed_marker_name(1)).exists(), (
        "an unknown sequence keeps the record for the next run"
    )


def test_a_completed_run_clears_only_the_records_a_floor_explains(
    tmp_path: Path,
) -> None:
    """Records at or above the floor still stand for unreported removals."""
    files = _private_archive(tmp_path)
    for sequence in (1, 2, 4):
        write_private(files.archive_dir / removed_marker_name(sequence), b"")

    clear_covered(files.archive_dir, 2)

    assert removed_sequences(files.archive_dir) == frozenset({2, 4}), (
        "the record at the floor is kept, because the floor does not cover it"
    )


def test_cleanup_propagates_a_removal_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record the run cannot retire is a maintenance fault, not silence."""
    files = _private_archive(tmp_path)
    write_private(files.archive_dir / removed_marker_name(1), b"")
    monkeypatch.setattr(
        outcome_segment_removed,
        "remove_private_files",
        refuse_removal_without_unlinking,
    )

    with pytest.raises(OSError, match="injected removal failure"):
        clear_covered(files.archive_dir, 2)


def test_clearing_a_missing_directory_does_nothing(tmp_path: Path) -> None:
    """A store that never wrote a record has none to clear or reconcile."""
    files = store_layout(tmp_path)

    clear_covered(files.archive_dir, 2)
    reconcile_removals(files)

    assert removed_sequences(files.archive_dir) == frozenset(), (
        "an absent archive directory holds no records"
    )


def test_a_temporary_beside_the_records_is_not_a_removal(tmp_path: Path) -> None:
    """Only a name this code writes is evidence of an intentional removal."""
    files = _private_archive(tmp_path)
    (files.archive_dir / f"{removed_marker_name(6)}.tmp").write_text(
        "{}", encoding="utf-8"
    )

    assert removed_sequences(files.archive_dir) == frozenset(), (
        "a temporary's name is not a record"
    )


def test_a_run_outcome_without_deletions_leaves_the_floor_alone(
    tmp_path: Path,
) -> None:
    """A run that removed nothing derives the floor it recorded."""
    files = _private_archive(tmp_path)

    assert _recomputed_floor(files) == 1, "no deletion and no record advance it"


@pytest.mark.parametrize("case", ["missing-directory", "missing-source"])
def test_record_removal_refuses_a_source_that_is_already_absent(
    tmp_path: Path, case: str
) -> None:
    """A rename with nothing to move publishes no record and reports the fault.

    The source's directory may be absent, or the directory may exist with no
    file to rename. Both leave the store without a record.
    """
    files = _private_archive(tmp_path)
    if case == "missing-source":
        ensure_private_directory(files.sealed_dir)

    if case == "missing-directory":
        with pytest.raises(OSError, match="needs its source and archive"):
            record_removal(
                files.archive_dir,
                1,
                files.sealed_dir / segment_name(1),
            )
    else:
        with pytest.raises(FileNotFoundError):
            record_removal(
                files.archive_dir,
                1,
                files.sealed_dir / segment_name(1),
            )
    assert removed_sequences(files.archive_dir) == frozenset(), (
        "an absent source cannot be recorded as a removal"
    )


def test_an_archive_removal_records_the_archive_itself(tmp_path: Path) -> None:
    """An archived sequence is recorded by renaming its archive."""
    files = _private_archive(tmp_path)
    write_private(files.archive_dir / archive_name(1), b"compressed")

    record_removal(
        files.archive_dir,
        1,
        files.archive_dir / archive_name(1),
    )

    assert not (files.archive_dir / archive_name(1)).exists(), (
        "the archive left the live names"
    )
    assert removed_sequences(files.archive_dir) == frozenset({1}), (
        "the record proves the removal"
    )
