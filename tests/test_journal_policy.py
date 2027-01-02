"""The summary policy and its totals, without a supervisor."""

import pytest

from buildlimits.journal_success import SLOW_SECONDS, JournalPolicy
from buildlimits.summary_totals import SummaryTotals

SUMMARY = JournalPolicy.from_setting("summary")
EACH = JournalPolicy.from_setting("each")
QUICK = SLOW_SECONDS - 0.001


@pytest.mark.parametrize(
    ("placement", "is_summarized"),
    [
        (("admitted", "none", QUICK), True),
        (("admitted", "none", SLOW_SECONDS), False),
        (("admitted", "graceful", QUICK), False),
        (("admitted", "immediate", QUICK), False),
        (("launch_failed", "none", QUICK), False),
    ],
)
def test_only_a_quick_admission_outside_a_stop_is_summarized(
    placement: tuple[str, str, float], *, is_summarized: bool
) -> None:
    """Everything else keeps its span, and ``each`` keeps every span."""
    assert SUMMARY.summarizes_placement(*placement) is is_summarized, "summary mode"
    assert not EACH.summarizes_placement(*placement), "each mode"


@pytest.mark.parametrize(
    ("result", "is_summarized", "is_apart"),
    [
        (("none", 0, QUICK), True, False),
        (("none", 0, SLOW_SECONDS), False, True),
        (("none", 1, SLOW_SECONDS), False, False),
        (("save_failed", 0, SLOW_SECONDS), False, False),
    ],
)
def test_only_a_clean_quick_store_result_is_summarized(
    result: tuple[str, int, float], *, is_summarized: bool, is_apart: bool
) -> None:
    """A slow success is kept apart in either mode; a failure is never timed."""
    assert SUMMARY.summarizes_store(*result) is is_summarized, "summary mode"
    assert not EACH.summarizes_store(*result), "each mode"
    assert JournalPolicy.keeps_apart(*result) is is_apart, "kept apart by the writer"


@pytest.mark.parametrize("event", ["shim_rank_fallback", "rank_report_failure"])
def test_the_ranking_events_are_summarized_only_in_summary_mode(event: str) -> None:
    """``each`` restores one record for each occurrence."""
    assert SUMMARY.summarizes_rank(event), "summary mode counts it"
    assert not EACH.summarizes_rank(event), "each mode writes it"
    assert not SUMMARY.summarizes_rank("oom_rank_failure"), "other events are written"


def test_the_totals_keep_the_count_the_longest_and_the_running_ranks() -> None:
    """A delivered record ends the interval but not the running totals."""
    totals = SummaryTotals()
    assert not totals.fields(), "nothing to say yet"
    totals.note_placement(0.2)
    totals.note_placement(0.7)
    totals.note_rank("shim_rank_fallback", shim_rank_fallbacks=3, other=9)
    totals.note_rank("rank_report_failure", rank_report_failures=2)

    fields = totals.fields()
    assert fields["scope_placements"] == 2, "every placement counts"
    assert fields["scope_placement_seconds_max"] == pytest.approx(0.7), "the longest"
    assert fields["shim_rank_fallbacks"] == 3, "the fallback total"
    assert fields["rank_report_failures"] == 2, "the report fault total"
    totals.settle()
    assert sorted(totals.fields()) == [
        "rank_report_failures",
        "shim_rank_fallbacks",
    ], "running totals repeat"


def test_an_event_without_a_running_total_is_refused() -> None:
    """A new event cannot be swallowed by counting it as nothing."""
    totals = SummaryTotals()
    with pytest.raises(ValueError, match="oom_rank_failure"):
        totals.note_rank("oom_rank_failure", shim_rank_fallbacks=1)
    assert not totals.fields(), "nothing was counted"
