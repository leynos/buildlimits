"""A summary counts where it was written, so a window's edge moves with it."""

import datetime as dt
import json
import subprocess
import typing as typ

import pytest

from buildlimits import metrics_query
from buildlimits.metrics_records import SUPERVISOR_UNIT
from buildlimits.metrics_report import report

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_NOW = dt.datetime(2027, 1, 1, 12, 0, tzinfo=dt.UTC)
_SUMMARY = {
    "BUILD_LIMITS_SCHEMA": "1",
    "BUILD_LIMITS_SOURCE": "supervisor",
    "BUILD_LIMITS_EVENT": "outcome_store",
    "BUILD_LIMITS_STORE_OPERATION": "append",
    "BUILD_LIMITS_STORE_REASON": "none",
    "BUILD_LIMITS_STORE_RECORDS": "7",
    "BUILD_LIMITS_STORE_DISCARDED": "0",
    "BUILD_LIMITS_STORE_EVENTS": "5",
    "BUILD_LIMITS_RECORD_SHAPE": "2",
    "_SYSTEMD_USER_UNIT": SUPERVISOR_UNIT,
}


def _journal(
    written: dt.datetime, summary: dict[str, str] | None = None
) -> cabc.Callable[[cabc.Sequence[str]], subprocess.CompletedProcess[str]]:
    """Answer as journalctl does: only entries written since the bound."""

    def run(argv: cabc.Sequence[str]) -> subprocess.CompletedProcess[str]:
        """Filter the one entry by the query's ``--since``."""
        (since,) = [arg for arg in argv if arg.startswith("--since=-")]
        seconds = metrics_query.window_seconds(since.removeprefix("--since=-"))
        stamp = str(int(written.timestamp() * 1_000_000))
        entry = json.dumps((summary or _SUMMARY) | {"__REALTIME_TIMESTAMP": stamp})
        is_inside = written >= _NOW - dt.timedelta(seconds=seconds)
        return subprocess.CompletedProcess(argv, 0, entry if is_inside else "", "")

    return run


@pytest.mark.parametrize(
    ("age_seconds", "store"),
    [(3601, None), (3599, {"append": 5})],
    ids=["just-outside", "just-inside"],
)
def test_a_summary_is_counted_whole_or_not_at_all(
    age_seconds: int, store: dict[str, int] | None
) -> None:
    """Its operations ran before it was written; the window cannot split them."""
    written = _NOW - dt.timedelta(seconds=age_seconds)
    document = report(metrics_query.query("1h", runner=_journal(written)))

    section = typ.cast("dict[str, dict[str, object]]", document["cache_outcomes"])
    assert section.get("store", {}).get("operations") == store, "all or nothing"
    note = typ.cast("str", document.get("summary_window_note", ""))
    assert ("60 seconds" in note and "longer" in note) is (store is not None), (
        "a report holding summaries says how far its edges can move"
    )


@pytest.mark.parametrize(
    ("event", "field"),
    [("gauges", "SCOPE_PLACEMENTS"), ("outcome_reading", "SELECTIONS")],
)
def test_every_summary_family_carries_the_edge_note(event: str, field: str) -> None:
    """Placement and decision counts move with their summary too."""
    entry = {key: value for key, value in _SUMMARY.items() if "_STORE_" not in key} | {
        "BUILD_LIMITS_EVENT": event,
        f"BUILD_LIMITS_{field}": "3",
    }
    written = _NOW - dt.timedelta(seconds=1)

    document = report(metrics_query.query("1h", runner=_journal(written, entry)))

    assert "summary_window_note" in document, "the report says how edges move"


@pytest.mark.parametrize(
    ("source", "is_noted"), [("supervisor", True), ("adapter", False)]
)
def test_a_window_ending_before_the_first_summary_still_says_so(
    source: str, *, is_noted: bool
) -> None:
    """The report cannot know the mode, so any supervisor window is warned."""
    entry = {
        "BUILD_LIMITS_SCHEMA": "1",
        "BUILD_LIMITS_SOURCE": source,
        "BUILD_LIMITS_EVENT": "request_admitted",
        "BUILD_LIMITS_CACHE_PATH": "direct",
        "_SYSTEMD_USER_UNIT": SUPERVISOR_UNIT,
    }
    written = _NOW - dt.timedelta(seconds=1)

    document = report(metrics_query.query("1h", runner=_journal(written, entry)))

    note = typ.cast("str", document.get("summary_window_note", ""))
    assert ("if the supervisor summarizes" in note) is is_noted, (
        "a conditional note for a window with supervisor records"
    )
