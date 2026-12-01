"""Faults while retiring a removal record, and the reports they produce.

A record that cannot be withdrawn is cancelled; one that can be neither
withdrawn nor cancelled stops the run; and a cleanup that fails after the floor
is installed is reported without discarding the run's completed work.
"""

import datetime as dt
import json
import typing as typ
from pathlib import Path

from outcome_archive_helpers import (
    NOW,
    layout,
    policy,
    refuse,
    refuse_removal_without_unlinking,
    retain,
)
from outcome_sealed_helpers import marked_sealed_source, sealed_source
from outcome_test_helpers import records_at

from buildlimits import outcome_archive_state, outcome_segment_removed
from buildlimits.outcome_archive_fs import ensure_private_directory
from buildlimits.outcome_archive_render import write_report
from buildlimits.outcome_segment_removed import record_removal
from buildlimits.outcome_segments import sealed_marker_name, sealed_meta_name

if typ.TYPE_CHECKING:
    import pytest


def test_a_withdrawal_that_cannot_be_recorded_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A marker that can be neither removed nor cancelled stops the run.

    Suppressing both failures would leave a marker that could excuse a later
    loss of the sequence the store still holds.
    """
    marked_sealed_source(tmp_path, 1)
    monkeypatch.setattr(
        outcome_segment_removed,
        "remove_private_files",
        refuse_removal_without_unlinking,
    )
    monkeypatch.setattr(
        outcome_segment_removed, "atomic_write_json", refuse_removal_without_unlinking
    )

    report = retain(tmp_path, policy(1_000_000, max_age_days=0, max_bytes=0))

    assert report.status == "failed", "the maintenance fault stops the run"
    assert report.reason == "unreadable", "the closed reason names the fault"


def test_a_cleanup_that_cannot_retire_records_is_reported_and_persisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed record cleanup is a maintenance fault in the report."""
    sealed_source(tmp_path, 1, records_at(NOW - dt.timedelta(hours=1), 1))
    monkeypatch.setattr(outcome_segment_removed, "clear_covered", refuse)

    report = retain(tmp_path, policy(1_000_000, max_age_days=0, max_bytes=1))

    assert report.status == "failed", "the timer retries the cleanup"
    assert report.reason == "marker_cleanup_failed", "the closed reason is named"
    assert report.maintenance.markers_cleared is False, (
        "the report says the records were not retired"
    )
    persisted = json.loads(
        layout(tmp_path).last_retain_file.read_text(encoding="utf-8")
    )
    assert persisted["reason"] == "marker_cleanup_failed", "the document agrees"
    assert persisted["maintenance"]["markers_cleared"] is False, (
        "the persisted maintenance state carries the fault"
    )


def test_a_cleanup_failure_keeps_the_reason_that_stopped_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The state-write fault outranks the cleanup fault in the reason."""
    sealed_source(tmp_path, 1, records_at(NOW - dt.timedelta(hours=1), 1))
    monkeypatch.setattr(outcome_archive_state, "write_floor", refuse)
    monkeypatch.setattr(outcome_segment_removed, "clear_covered", refuse)

    report = retain(tmp_path, policy(1_000_000, max_age_days=0, max_bytes=1))

    assert report.reason == "state_write_failed", "the primary reason is kept"
    assert report.maintenance.markers_cleared is False, (
        "the cleanup fault is still recorded"
    )


def test_markers_are_kept_when_no_floor_record_is_durable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A floor that could not be installed leaves its records for a retry."""
    files = marked_sealed_source(tmp_path, 1)
    monkeypatch.setattr(outcome_archive_state, "write_floor", refuse)
    monkeypatch.setattr(
        outcome_archive_state, "write_floor_after_failure", lambda *_a, **_k: False
    )

    report = retain(tmp_path, policy(1_000_000, max_age_days=0, max_bytes=1))

    assert report.reason == "state_write_failed", "the state fault is reported"
    assert report.maintenance.markers_cleared is False, (
        "the records are reported as not retired"
    )
    assert (files.archive_dir / "segment-000000000001.jsonl.removed").exists(), (
        "the marker is kept while no floor record is durable"
    )

    write_report(report, as_json=False)
    output = capsys.readouterr().out
    assert "removal records: not retired; the next firing retries" in output, (
        "the plain report warns that retirement must be retried"
    )


def test_a_partial_removal_leaves_no_orphaned_sealed_files(
    tmp_path: Path,
) -> None:
    """Metadata and a marker outliving their removed source are cleaned up."""
    from outcome_sealed_helpers import sealed_source

    sealed_source(tmp_path, 2, records_at(NOW - dt.timedelta(hours=1), 1))
    files = layout(tmp_path)
    ensure_private_directory(files.sealed_dir)
    ensure_private_directory(files.archive_dir)
    record_removal(files.archive_dir, 1)
    (files.sealed_dir / sealed_meta_name(1)).write_text("{}", encoding="utf-8")
    (files.sealed_dir / sealed_marker_name(1)).write_text("{}", encoding="utf-8")

    report = retain(tmp_path, policy(1_000_000, max_age_days=0, max_bytes=0))

    assert report.status == "ok", "the maintenance pass completes"
    assert not (files.sealed_dir / sealed_meta_name(1)).exists(), (
        "the orphaned metadata is removed"
    )
    assert not (files.sealed_dir / sealed_marker_name(1)).exists(), (
        "the orphaned marker is removed"
    )
