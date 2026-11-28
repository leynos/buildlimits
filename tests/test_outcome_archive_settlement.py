"""Settling the retention a bounded run leaves behind.

The follow-up passes re-read a store the writer may change without taking the
archive lock. These tests pin the ways a pass can be misled: an active file
that grows after a trim, a seal between the inventory and active reads, and a
quarantine that removes an entry the budget counted. They also pin that the
last permitted pass is confirmed settled rather than assumed.
"""

import collections.abc as cabc
import datetime as dt
import typing as typ
from pathlib import Path

from archive_cli_helpers import sealed_measured_source, sealed_source
from archive_seal_helpers import (
    seal_active,
    seal_on_each_archive,
    seal_one_row,
)
from outcome_archive_helpers import (
    NOW,
    archives,
    layout,
    policy,
    records,
    run,
    store_with_archive,
    write,
)
from segment_test_helpers import document, write_private

from buildlimits import (
    outcome_archive_files,
    outcome_archive_quarantine,
    outcome_archive_retain,
    outcome_segment_inventory,
)
from buildlimits.outcome_archive_exit import exit_status
from buildlimits.outcome_segment_inventory import read_inventory
from buildlimits.outcome_segments import archive_name, sidecar_name

if typ.TYPE_CHECKING:
    import pytest

    from buildlimits.outcome_archive_context import ActionResult, ArchiveContext
    from buildlimits.outcome_archive_history import ActiveHistory
    from buildlimits.outcome_archive_trim import Trim
    from buildlimits.outcome_segment_inventory import SegmentEntry


def test_a_trim_the_active_file_grows_past_is_applied_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same trim on a re-grown store is a new decision, not a repeat."""
    store_layout = store_with_archive(tmp_path, 10)[1]
    real = outcome_archive_files.recompress_archive

    def trim_then_grow(
        context: ArchiveContext, entry: SegmentEntry, trim: Trim
    ) -> ActionResult:
        """Rewrite the archive, then append rows to the active file."""
        result = real(context, entry, trim)
        write_private(store_layout.active, document(records(NOW, 4)))
        return result

    monkeypatch.setattr(outcome_archive_files, "recompress_archive", trim_then_grow)

    report = run(
        tmp_path, policy(segment_bytes=1_000_000, max_age_days=0, max_records=6)
    )

    trimmed = [
        action.sequence for action in report.actions if action.action == "trimmed"
    ]
    assert trimmed == [1, 1], (
        "the archive the active file outgrew is trimmed a second time"
    )
    assert report.retained_records == 6, "the settled store meets the record cap"
    assert report.status == "ok", "a settled run succeeds"


def test_a_seal_between_the_inventory_and_active_reads_is_replanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A seal during the follow-up read is seen rather than undercounted."""
    _, store_layout = store_with_archive(tmp_path, 1)
    real = outcome_archive_retain.active_history
    sealed = False

    def seal_then_read(
        path: Path,
        *,
        cutoff: dt.datetime | None = None,
        on_retry: cabc.Callable[[str, int, str], None] | None = None,
    ) -> ActiveHistory:
        """Seal five rows once, between the inventory and active reads."""
        nonlocal sealed
        if not sealed:
            sealed = True
            rows = records(NOW, 5)
            write_private(store_layout.active, document(rows))
            seal_active(store_layout, rows, 2)
            write_private(store_layout.active, document(records(NOW, 4)))
        return real(path, cutoff=cutoff, on_retry=on_retry)

    monkeypatch.setattr(outcome_archive_retain, "active_history", seal_then_read)

    report = run(
        tmp_path, policy(segment_bytes=1_000_000, max_age_days=0, max_records=5)
    )

    assert not read_inventory(store_layout).sealed, (
        "the source discovered beside the active read is archived"
    )
    assert report.retained_records == 5, "the sealed source counts towards the cap"
    assert report.status == "ok", "the retried pass settles the store"


def test_a_quarantined_source_does_not_evict_older_history(tmp_path: Path) -> None:
    """A source that leaves history invalidates the budget the plan computed."""
    store, store_layout = store_with_archive(tmp_path, 5)
    archive = archives(tmp_path)[0]
    sidecar = store_layout.archive_dir / sidecar_name(1)
    archive_before = archive.read_bytes()
    sidecar_before = sidecar.read_bytes()

    corrupt = sealed_measured_source(store, 2, records(NOW, 10))
    corrupt.write_bytes(b"not a cache outcome document\n")

    report = run(
        tmp_path, policy(segment_bytes=1_000_000, max_age_days=0, max_records=10)
    )

    actions = [(action.action, action.sequence) for action in report.actions]
    assert ("quarantined", 2) in actions, "the corrupt source is quarantined"
    assert ("deleted", 1) not in actions, "the older archive outlives the budget"
    assert archive.read_bytes() == archive_before, "the older archive is untouched"
    assert sidecar.read_bytes() == sidecar_before, "its sidecar still describes it"
    assert report.status == "corrupt", "the quarantine needs an operator"


def test_a_quarantine_whose_sync_fails_still_holds_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move that renamed before its sync failed may have removed history.

    ``quarantine_file`` renames the file and only then syncs the directory, so
    a sync failure leaves the file quarantined with no recorded action. The
    pass cannot prove the plan's budget is still true, so it must not evict.
    """
    store, _store_layout = store_with_archive(tmp_path, 5)
    archive = archives(tmp_path)[0]
    archive_before = archive.read_bytes()
    corrupt = sealed_measured_source(store, 2, records(NOW, 10))
    corrupt.write_bytes(b"not a cache outcome document\n")
    real_sync = outcome_archive_quarantine.fsync_directory
    calls = 0

    def fail_the_directory_sync(directory: Path) -> None:
        """Fail the sync that follows the rename, keeping the earlier one."""
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("injected sync failure")
        real_sync(directory)

    monkeypatch.setattr(
        outcome_archive_quarantine, "fsync_directory", fail_the_directory_sync
    )

    report = run(
        tmp_path, policy(segment_bytes=1_000_000, max_age_days=0, max_records=10)
    )

    actions = [(action.action, action.sequence) for action in report.actions]
    assert ("deleted", 1) not in actions, "the older archive outlives the budget"
    assert archive.read_bytes() == archive_before, "the older archive is untouched"
    assert report.status == "corrupt", "the failed move needs an operator"


def test_a_follow_up_replan_reports_the_pass_it_abandoned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A seal during a follow-up read reports the retry at its attempt."""
    _, store_layout = store_with_archive(tmp_path, 1)
    real = outcome_archive_retain.active_history
    calls = 0

    def seal_second_read(
        path: Path,
        *,
        cutoff: dt.datetime | None = None,
        on_retry: cabc.Callable[[str, int, str], None] | None = None,
    ) -> ActiveHistory:
        """Seal one row before the second active read returns."""
        nonlocal calls
        calls += 1
        if calls == 2:
            seal_one_row(store_layout, 2)
        return real(path, cutoff=cutoff, on_retry=on_retry)

    monkeypatch.setattr(outcome_archive_retain, "active_history", seal_second_read)
    monkeypatch.setattr(outcome_segment_inventory, "active_history", seal_second_read)
    notices: list[tuple[str, int, str]] = []

    def record(operation: str, attempt: int, category: str) -> None:
        """Keep one retry notice from the run."""
        notices.append((operation, attempt, category))

    report = run(
        tmp_path,
        policy(segment_bytes=1_000_000, max_age_days=30, max_records=5),
        on_retry=record,
    )

    assert ("retain", 1, "inventory_changed") in notices, (
        "the abandoned follow-up pass is reported"
    )
    assert report.status == "ok", "the retry settles the store"
    assert (layout(tmp_path).archive_dir / archive_name(2)).exists(), (
        "the source the seal created is archived by the next pass"
    )


def test_a_follow_up_quarantine_leaves_the_eviction_unrecorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reconcile that quarantines must not credit the pass's eviction.

    ``perform`` returns before its trim and delete steps once a quarantine has
    removed history the plan counted, so none of them ran. Recording them as
    done anyway would make the next pass filter the still-present entry as
    handled and end the run with the budget unmet. The archive here is old
    enough to delete and becomes measured only after the run archives it,
    which is why the first plan could not decide it.
    """
    store = tmp_path / "cache-outcomes.jsonl"
    write(store, (), policy(segment_bytes=1_000_000))
    sealed_measured_source(store, 1, records(NOW, 1))
    first = run(tmp_path, policy(segment_bytes=1_000_000, max_age_days=30))
    assert first.status == "ok", "the fixture archive is published"

    sealed_source(store, 2, document(records(NOW, 2)))
    sealed_source(store, 3, document(records(NOW - dt.timedelta(days=2), 2)))
    real = outcome_archive_files.archive_source

    def archive_and_reinstate(
        context: ArchiveContext, entry: SegmentEntry
    ) -> ActionResult:
        """Archive one source, leaving a corrupt copy of source two behind."""
        result = real(context, entry)
        if entry.sequence == 2:
            # A crash between publishing and releasing the source leaves the
            # pair for reconciliation; making the leftover unreadable is what
            # sends it to quarantine without a recorded failure.
            sealed_source(store, 2, b"not a cache outcome document\n")
        return result

    monkeypatch.setattr(outcome_archive_files, "archive_source", archive_and_reinstate)

    report = run(tmp_path, policy(segment_bytes=1_000_000, max_age_days=1))

    actions = [(action.action, action.sequence) for action in report.actions]
    assert ("quarantined", 2) in actions, "the leftover duplicate is quarantined"
    assert ("deleted", 3) in actions, "the expired archive is deleted once settled"
    assert not (layout(tmp_path).archive_dir / archive_name(3)).exists(), (
        "the expired archive does not outlive the run"
    )
    assert report.status == "ok", (
        "a later pass applies the eviction the quarantine held"
    )


def test_the_last_permitted_pass_is_confirmed_settled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Work finished by the third pass reports ok, not unsettled."""
    store = tmp_path / "cache-outcomes.jsonl"
    write(store, (), policy(segment_bytes=1_000_000))
    sealed_measured_source(store, 1, records(NOW, 1))
    seal_on_each_archive(monkeypatch, store, 4)

    report = run(tmp_path, policy(max_age_days=0))

    assert not read_inventory(layout(tmp_path)).sealed, "every source is archived"
    assert len(archives(tmp_path)) == 4, "each seal becomes its own archive"
    assert report.status == "ok", "a store settled by the last pass is not retryable"
    assert exit_status(report.status) == 0, "the timer records a successful firing"
