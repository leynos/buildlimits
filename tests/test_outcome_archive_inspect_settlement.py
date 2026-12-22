"""Settled readings for an inspection and a dry run.

Neither operation changes a file, so what they report is exactly one pair of
inventory and active readings. These tests pin that a seal between the pair is
retried rather than counted twice or not at all, and that a store which keeps
moving is reported as retryable instead of being described from a torn pair.
"""

import collections.abc as cabc
import datetime as dt
import itertools
import typing as typ
from pathlib import Path

from archive_seal_helpers import seal_five_rows_once, seal_one_row
from outcome_archive_helpers import (
    NOW,
    archives,
    layout,
    policy,
    run,
    store_with_archive,
)

from buildlimits import outcome_archive_retain, outcome_segment_inventory
from buildlimits.outcome_archive import RunOptions, inspect_store
from buildlimits.outcome_archive_exit import EXIT_TEMPFAIL, exit_status

if typ.TYPE_CHECKING:
    import pytest

    from buildlimits.outcome_archive_history import ActiveHistory


def test_inspection_retries_a_seal_at_its_active_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inspection counts the sealed rows instead of a torn inventory pair.

    A seal between inspection's inventory scan and its active read would leave
    the pair counting neither the sealed copy nor the rows that left the active
    file. The retried reading describes one version, so the report and the plan
    agree with the store the inspector was shown.
    """
    _, store_layout = store_with_archive(tmp_path, 1)
    seal_five_rows_once(store_layout, monkeypatch)

    report = inspect_store(
        layout(tmp_path),
        policy(
            segment_bytes=1_000_000,
            max_age_days=30,
            max_bytes=15_000_000_000,
        ),
        options=RunOptions(now=NOW),
    )

    assert report.dry_run, "inspection never changes the store"
    assert report.status == "ok", "the retried reading describes one version"
    assert report.retained_records == 8, (
        "the archive, the sealed source and the active rows all count"
    )
    assert report.observed_until == NOW + dt.timedelta(minutes=4), (
        "the span reaches the newest row in the sealed source"
    )
    assert report.plan is not None, "inspection reports the plan it would run"
    assert report.plan.archive == 1, "the sealed source discovered by the retry"
    assert len(archives(tmp_path)) == 1, "inspection publishes nothing"


def test_a_dry_run_retries_a_seal_at_its_active_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry run reports the same settled version inspection reports.

    The report is built from the inventory and active file the plan was
    planned against, so a seal between them cannot make the plan and its
    figures describe different versions of the store.
    """
    _, store_layout = store_with_archive(tmp_path, 1)
    seal_five_rows_once(store_layout, monkeypatch)

    report = run(
        tmp_path, policy(segment_bytes=1_000_000, max_age_days=30), dry_run=True
    )

    assert report.dry_run, "no file was changed"
    assert report.status == "ok", "the retried reading describes one version"
    assert report.retained_records == 8, (
        "the archive, the sealed source and the active rows all count"
    )
    assert report.plan is not None, "a dry run reports the plan it would run"
    assert report.plan.archive == 1, "the sealed source discovered by the retry"


def test_inspection_reports_unsettled_when_no_snapshot_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inspection never reports a plan from a store that keeps moving.

    A writer that seals on every bounded reading leaves no inventory and
    active pair describing one version. Reporting the last pair as a complete
    inspection would undercount history, so inspection reports a retryable
    result and no plan instead.
    """
    _, store_layout = store_with_archive(tmp_path, 1)
    real = outcome_archive_retain.active_history
    sequences = itertools.count(2)

    def seal_on_every_read(
        path: Path,
        *,
        cutoff: dt.datetime | None = None,
        on_retry: cabc.Callable[[str, int, str], None] | None = None,
    ) -> ActiveHistory:
        """Seal one fresh source at every active read."""
        seal_one_row(store_layout, next(sequences))
        return real(path, cutoff=cutoff, on_retry=on_retry)

    monkeypatch.setattr(outcome_archive_retain, "active_history", seal_on_every_read)
    monkeypatch.setattr(outcome_segment_inventory, "active_history", seal_on_every_read)

    report = inspect_store(
        layout(tmp_path),
        policy(
            segment_bytes=1_000_000,
            max_age_days=30,
            max_bytes=15_000_000_000,
        ),
    )

    assert report.status == "unsettled", "no reading describes the whole store"
    assert exit_status(report.status) == EXIT_TEMPFAIL, "the timer retries the run"
    assert report.dry_run, "inspection is still a dry run"
    assert report.plan is None, "no torn pair is reported as a plan"
    assert report.limits is not None, "the configured limits are still reported"
    assert report.limits.max_bytes == 15_000_000_000, (
        "the configured budget is not replaced by an unset value"
    )
    assert report.budget_bytes == 15_000_000_000, (
        "the report budget matches the reported limits"
    )


def _snapshot(root: Path) -> dict[str, tuple[int, int, bytes]]:
    """Return every file's mode, modification time and bytes.

    Returns
    -------
    dict[str, tuple[int, int, bytes]]
        The snapshot keyed by path relative to ``root``.
    """
    return {
        str(path.relative_to(root)): (
            path.stat().st_mode,
            path.stat().st_mtime_ns,
            path.read_bytes(),
        )
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_an_inspection_changes_no_file(tmp_path: Path) -> None:
    """An inspection is read-only, including the state files it reads."""
    store_with_archive(tmp_path, 1)
    before = _snapshot(tmp_path)

    report = inspect_store(
        layout(tmp_path),
        policy(segment_bytes=1_000_000, max_age_days=30),
        options=RunOptions(now=NOW),
    )

    assert report.dry_run, "the report says nothing was changed"
    assert report.status == "ok", "the store is readable"
    assert _snapshot(tmp_path) == before, (
        "no file, timestamp or byte changed during the inspection"
    )
