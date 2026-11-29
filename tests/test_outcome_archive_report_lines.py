"""The plain report's timing lines, which a journal reader checks a run by."""

import datetime as dt
import typing as typ

from buildlimits.outcome_archive_render import write_report
from buildlimits.outcome_archive_report import Maintenance, RunReport
from buildlimits.utc_text import utc_text

if typ.TYPE_CHECKING:
    import pytest

_START = dt.datetime(2026, 11, 19, 1, 2, 3, tzinfo=dt.UTC)


def test_the_plain_report_names_its_start_and_elapsed_time(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A journal reader can see when a firing began and how long it took.

    The JSON document already carried both times; the plain form an operator
    reads from the journal did not, so a slow or stalled firing was invisible
    beside a status that looked normal.
    """
    report = RunReport(
        status="ok",
        started_at=_START,
        finished_at=_START + dt.timedelta(milliseconds=1250),
    )

    write_report(report, as_json=False)

    output = capsys.readouterr().out
    assert f"started: {utc_text(_START)}" in output, "the start is the run's own"
    assert "elapsed: 1.250s" in output, "the duration is the report's span"


def test_a_failed_record_cleanup_is_named_in_the_plain_report(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A cleanup the floor could not finish is visible to a journal reader."""
    report = RunReport(
        status="failed",
        started_at=_START,
        finished_at=_START,
        reason="marker_cleanup_failed",
        maintenance=Maintenance(markers_cleared=False, reason="marker_cleanup_failed"),
    )

    write_report(report, as_json=False)

    output = capsys.readouterr().out
    assert "removal records: not retired; the next firing retries" in output, (
        "the cleanup fault is named"
    )


def test_an_unavailable_boot_clock_is_named_in_the_plain_report(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A boot source that applied no guard is visible to a journal reader."""
    report = RunReport(
        status="ok",
        started_at=_START,
        finished_at=_START,
        clock_boot_state="unavailable",
    )

    write_report(report, as_json=False)

    output = capsys.readouterr().out
    assert "boot clock: unavailable; no guard was applied" in output, (
        "the boot-clock state is named"
    )


def test_a_truncated_gap_list_is_named_in_the_plain_report(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The plain report says when the missing-sequence list was cut short."""
    report = RunReport(
        status="ok",
        started_at=_START,
        finished_at=_START,
        gaps=(1, 2, 3),
        gaps_truncated=True,
    )

    write_report(report, as_json=False)

    output = capsys.readouterr().out
    assert "gaps: 1, 2, 3" in output, "the listed gaps are printed"
    assert "gaps truncated: more than 3 sequences are missing" in output, (
        "the truncation is named rather than left implicit"
    )
