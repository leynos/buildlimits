"""The drain fault report's wording, truncation and deduplication."""

from drain_fault_helpers import Journal, blank, record, record_twice

from buildlimits import drain_faults
from buildlimits.cache_backend import LiveCacheWorkError
from buildlimits.drain_guidance import FAULT_PREFIXES
from buildlimits.sccache import SccacheError


def test_a_long_fault_is_truncated_before_it_is_stored_and_journalled() -> None:
    """Only the first 400 characters of the probe detail survive."""
    detail = "x" * 450
    journal = Journal()

    state = record(SccacheError(detail), journal)

    assert state.fault == detail[:400], "the stored detail is truncated"
    assert journal.lines == [f"{FAULT_PREFIXES['manager']}{detail[:400]}"], (
        "the journal uses the same truncated detail"
    )


def test_a_non_ascii_fault_is_ascii_escaped_in_state_and_journal() -> None:
    """The stored and journalled detail are ASCII-escaped."""
    expected = "\\xe9" * 10
    journal = Journal()

    state = record(SccacheError("é" * 10), journal)

    assert state.fault == expected, "the stored detail is escaped"
    assert state.fault.isascii(), "no non-ASCII text remains"
    assert journal.lines[0].endswith(expected), "the journal uses the escaped detail"


def test_a_live_work_fault_keeps_its_retained_work_prefix() -> None:
    """A live-work fault names the retained work and keeps its root count."""
    journal = Journal()
    error = LiveCacheWorkError("visible compiler roots=2", roots=2)

    state = record(error, journal)

    assert state.fault == "retained detached work: visible compiler roots=2", (
        "the live-work wording is retained"
    )
    assert state.kind == "live_work", "the classification reaches the state"
    assert state.fault_roots == 2, "the root count reaches the trigger"
    assert journal.lines == [f"{FAULT_PREFIXES['live_work']}{state.fault}"], (
        "the journal uses the live-work prefix"
    )


def test_repeating_a_fault_spends_attempts_but_journals_once() -> None:
    """A repeated fault is deduplicated while its attempts still accumulate."""
    state, journal = record_twice(SccacheError("unavailable"))

    assert state.attempts == 2, "each observation spends an attempt"
    assert journal.writes == 1, "the unchanged wording is written once"
    assert journal.lines == [f"{FAULT_PREFIXES['manager']}unavailable"], (
        "the retained line is the fault detail"
    )


def test_the_retry_budget_installs_guidance_once() -> None:
    """The exhausted budget sets the backoff and journals the guidance."""
    state, journal, ports = blank()

    for _ in range(drain_faults.DRAIN_FAILURE_LIMIT):
        drain_faults.record_fault(state, SccacheError("unavailable"), ports)

    assert state.next_poll == drain_faults.DRAIN_RETRY_SECONDS, (
        "the injected clock sets the backoff"
    )
    assert state.action_kind == "manager", "the manager guidance is installed"
    assert any(
        line.startswith("drain requires operator action: ") for line in journal.lines
    ), "the mandatory guidance is journalled"
