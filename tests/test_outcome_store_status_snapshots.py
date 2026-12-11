"""Status snapshots that refuse to pair a size with rows they cannot describe.

The writer publishes an ``ActiveHistory`` snapshot for the status read. When a
rollback leaves a fragment or the active file cannot be found, the size and the
row count describe different states, and the snapshot must say so rather than
present the pair as a complete measurement.
"""

import dataclasses as dc
import datetime as dt
import threading
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from outcome_archive_helpers import records
from outcome_result_waits import wait_for_results, wait_for_snapshot
from outcome_retention_helpers import policy, running_writer, seed
from outcome_store_fixture_helpers import loaded_store_files
from outcome_test_helpers import STORE_EPOCH as NOW
from outcome_test_helpers import window_summary
from segment_test_helpers import history_policy

from buildlimits import (
    outcome_records,
    outcome_store_io,
    outcome_store_state,
    outcome_store_status,
)

if typ.TYPE_CHECKING:
    from buildlimits.outcome_archive_history import ActiveHistory


def published_snapshot(files: outcome_store_state.StoreFiles) -> ActiveHistory:
    """Publish the worker's current state and return the status read.

    Returns
    -------
    ActiveHistory
        The snapshot a supervisor would see after this state.
    """
    files.publish_snapshot()
    return files.retention()


def assert_unpaired(snapshot: ActiveHistory, reason: str) -> None:
    """Require a snapshot to refuse to pair its size with its row count.

    Parameters
    ----------
    snapshot : ActiveHistory
        The reported active history.
    reason : str
        The closed reason the snapshot must name.
    """
    assert snapshot.has_metadata is False, f"the {reason} state is not a measured one"
    assert snapshot.reason == reason, f"the reason names {reason}"


def loaded_with_a_row(path: Path) -> outcome_store_state.StoreFiles:
    """Load an empty store and append one complete row to it.

    Returns
    -------
    StoreFiles
        The loaded writer state, holding the row it just appended.
    """
    files = loaded_store_files(path, policy=history_policy(1 << 20), now=NOW)
    record = window_summary()
    files.append(outcome_records.encode_line(record).encode("utf-8"), record)
    return files


def test_a_failed_rollback_is_never_paired_with_the_row_count(
    tmp_path: Path,
) -> None:
    """The status snapshot reports a fragment as an unpaired measurement.

    The writer cannot remove a fragment its rollback could not truncate until
    its next compaction, so the status read must mark the size incomplete
    rather than present it beside a row count it does not describe.
    """
    path = tmp_path / "cache-outcomes.jsonl"
    files = loaded_store_files(path, policy=history_policy(1 << 20), now=NOW)
    record = window_summary()
    line = outcome_records.encode_line(record).encode("utf-8")

    def tear(target: Path, _line: bytes) -> None:
        """Leave half a line behind, then report the failed rollback."""
        with target.open("ab") as handle:
            handle.write(b'{"format":')
        raise outcome_store_io.TornTailError("rollback refused")

    with mock.patch.object(outcome_store_state, "append_line", tear):
        files.append(line, record)
    unrepaired = published_snapshot(files)

    assert_unpaired(unrepaired, "repair_pending")
    assert unrepaired.records == 0, "the refused row is not counted"
    assert unrepaired.bytes == path.stat().st_size, (
        "the fragment is still part of the file's measured size"
    )

    assert files.compact() is True, "the next compaction repairs the file"
    repaired = published_snapshot(files)

    assert repaired.has_metadata is True, "the repaired file is one state again"
    assert repaired.records == 0, "the refused row was never retained"
    assert repaired.bytes == path.stat().st_size, "the size is the new file's"
    assert repaired.bytes < unrepaired.bytes, "the fragment is gone"


def test_a_missing_active_file_is_not_reported_as_an_empty_one(
    tmp_path: Path,
) -> None:
    """A file the writer cannot find is not a complete zero-byte state.

    A seal moves the active file into the sealed directory before it installs
    the replacement. If that installation fails, the writer still holds rows
    while the path holds no file at all, so the published snapshot must mark
    the state incomplete rather than pair a zero-byte size with those rows.
    """
    path = tmp_path / "cache-outcomes.jsonl"
    files = loaded_with_a_row(path)
    path.unlink()

    snapshot = published_snapshot(files)
    assert_unpaired(snapshot, "unreadable")


def test_an_idle_expiry_reports_the_compaction_it_performed(tmp_path: Path) -> None:
    """The worker republishes only when the age bound rewrote the file."""
    path = tmp_path / "cache-outcomes.jsonl"
    clock = [NOW]
    base = history_policy(1 << 20)
    files = loaded_store_files(
        path,
        policy=dc.replace(base, max_age=dt.timedelta(hours=1)),
        now=NOW,
        wall_clock=lambda: clock[0],
    )
    record = window_summary(observed_at=NOW)
    files.append(outcome_records.encode_line(record).encode("utf-8"), record)
    clock[0] = NOW + dt.timedelta(hours=2)

    assert files.expire_if_aged() is True, "the aged row is compacted away"
    assert files.expire_if_aged() is False, "a compacted store has nothing to expire"


def test_a_status_read_does_not_publish_state(tmp_path: Path) -> None:
    """A read returns the recorded state without replacing it."""
    files = loaded_with_a_row(tmp_path / "cache-outcomes.jsonl")
    files.publish_snapshot()
    recorded = files._published
    assert recorded is not None, "the worker published one completed state"

    first = files.retention()
    second = files.retention()

    assert files._published is recorded, (
        "a status read leaves the published state untouched"
    )
    assert first == second, "repeated reads describe the same state"


def test_publishing_records_one_coherent_state(tmp_path: Path) -> None:
    """The publish path pairs one row count with the bytes of that state."""
    files = loaded_with_a_row(tmp_path / "cache-outcomes.jsonl")

    files.publish_snapshot()

    snapshot = files.retention()
    assert snapshot.has_metadata is True, "the completed state is measured"
    assert snapshot.records == len(files.records), "the snapshot counts its rows"
    assert snapshot.bytes == files.path.stat().st_size, (
        "the snapshot size is the active file's size in the same state"
    )


def _observe_the_held_first_publish(
    path: Path, *, reason: str = "none", timeout: float = 20.0
) -> tuple[ActiveHistory, ActiveHistory]:
    """Hold the first status publication back and read status around it.

    Returns
    -------
    tuple[ActiveHistory, ActiveHistory]
        The status read while the publication was held, and the one read after
        its release.
    """
    release = threading.Event()
    publish = outcome_store_status.publish_snapshot

    def held_publish(files: outcome_store_state.StoreFiles) -> None:
        """Publish only once the test has looked at the unpublished state."""
        release.wait()
        publish(files)

    with (
        mock.patch.object(outcome_store_status, "publish_snapshot", held_publish),
        running_writer(path, policy(), NOW) as writer,
    ):
        # The release is inside the writer's scope so that a failed wait still
        # frees the worker before the writer is closed; otherwise shutdown
        # waits out its bound on the held publication and replaces the failure.
        try:
            wait_for_results(
                writer, operation="compact", reason=reason, timeout=timeout
            )
            unpublished = writer.retention()
            release.set()
            published = wait_for_snapshot(writer)
        finally:
            release.set()
    return unpublished, published


def test_a_result_does_not_wait_for_the_first_snapshot(tmp_path: Path) -> None:
    """The startup result precedes the snapshot, so a status read waits for it.

    The first publication is held back, which is the order a loaded host can
    produce unaided: the worker reports the compaction, then publishes. Until
    it does, the status read is the closed ``not_loaded`` answer, not a stale
    or partial one.
    """
    path = tmp_path / "cache-outcomes.jsonl"
    rows = records(NOW - dt.timedelta(hours=1), 2)
    seed(path, rows)

    unpublished, published = _observe_the_held_first_publish(path)

    assert unpublished.reason == "not_loaded", "no snapshot exists before the publish"
    assert published.has_metadata is True, "the published snapshot is a measured one"
    assert published.records == len(rows), "the snapshot counts the loaded rows"


def test_a_failed_wait_is_not_masked_by_the_held_publication(tmp_path: Path) -> None:
    """The wait's own failure surfaces; shutdown must not wait on the barrier."""
    path = tmp_path / "cache-outcomes.jsonl"
    seed(path, records(NOW - dt.timedelta(hours=1), 2))

    with pytest.raises(pytest.fail.Exception, match="did not report compact"):
        _observe_the_held_first_publish(path, reason="save_failed", timeout=0.2)
