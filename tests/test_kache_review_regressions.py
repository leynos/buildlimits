"""Regressions for bounded event framing and output identity."""

import os
from pathlib import Path

import pytest
from kache_event_fixtures import _event_line

from buildlimits.kache_assignment import _directory_of
from buildlimits.kache_events import EventTail, parse_event


@pytest.mark.parametrize(
    ("path", "parent"), [("/libx.rlib", "/"), ("/o1//libx.rlib", "/o1")]
)
def test_output_parent_is_normalized(path: str, parent: str) -> None:
    """Matching output directories use the same path normalization."""
    assert _directory_of(path) == parent, "equivalent parents must match"


def test_nested_json_is_missing_evidence() -> None:
    """Malformed nesting cannot escape into group completion."""
    assert parse_event("[" * 20000 + "0" + "]" * 20000) is None, "deep JSON is rejected"


def test_split_overlong_line_counts_once(tmp_path: Path) -> None:
    """A discarded line stays discarded until its terminating newline."""
    path = tmp_path / "events.jsonl"
    tail = EventTail(path, max_line=200)
    tail.start()
    path.write_bytes(b"x" * 201)
    tail.read_new()
    with path.open("ab") as stream:
        stream.write(b"x" * 220 + b"\n" + _event_line().encode())
    tail.read_new()
    assert tail.counts["malformed"] == 1, "one physical overlong line is one error"
    assert len(tail.events) == 1, "the following valid event survives"


def test_event_queries_do_not_mutate_tail(tmp_path: Path) -> None:
    """Repeated reads preserve buffered evidence and its counters."""
    path = tmp_path / "events.jsonl"
    tail = EventTail(path)
    tail.start()
    path.write_text(_event_line())
    tail.read_new()
    before = (tail.events, tail.counts.copy(), tail.offset, tail.last_gap)
    assert tail.events == tail.events, "the query returns stable evidence"
    assert (tail.events, tail.counts, tail.offset, tail.last_gap) == before, (
        "queries preserve state"
    )


def test_report_queries_preserve_counters() -> None:
    """Status and metric projections cannot consume source evidence."""
    from buildlimits.metrics_records import Record
    from buildlimits.metrics_report_kache import kache_section
    from buildlimits.outcome_shell_stats import OutcomeCounters
    from buildlimits.outcome_shell_status import describe

    counters = OutcomeCounters(label_evidence={"malformed": 3})
    before = counters.describe()
    assert describe(enabled=True, counters=counters)["enabled"], "status is enabled"
    fields = {"kache_events_malformed": "3"}
    records = (Record("supervisor", "outcome_reading", fields, None),)
    evidence = kache_section(records)["kache_evidence"]
    assert isinstance(evidence, dict), evidence
    assert evidence["malformed"] == 3, "the report includes evidence"
    assert fields == {"kache_events_malformed": "3"}, "reporting preserves its input"
    assert counters.describe() == before, "status leaves counters untouched"


def test_refresh_reports_injected_read_failure(tmp_path: Path) -> None:
    """A failed filesystem command returns an explicit failure result."""
    from buildlimits.kache_file import OSFileReader

    class DeniedReader(OSFileReader):
        """Refuse the descriptor metadata command."""

        @staticmethod
        def fstat(descriptor: int) -> os.stat_result:
            """Raise the simulated environmental failure."""
            raise PermissionError("fixture denial")

    path = tmp_path / "events.jsonl"
    path.touch()
    tail = EventTail(path)
    tail.start(DeniedReader())
    result = tail.read_new()
    assert result.has_read_error, "the caller receives the failed read outcome"
    assert not result.is_caught_up, "failed evidence cannot be treated as complete"


def test_exact_line_cap_waits_for_newline(tmp_path: Path) -> None:
    """A complete event at the byte cap survives a delayed newline."""
    path = tmp_path / "events.jsonl"
    raw = _event_line().rstrip("\n").encode()
    tail = EventTail(path, max_line=len(raw))
    tail.start()
    path.write_bytes(raw)
    tail.read_new()
    assert tail.counts["malformed"] == 0, "the cap itself is valid"
    with path.open("ab") as stream:
        stream.write(b"\n")
    tail.read_new()
    assert len(tail.events) == 1, "the completed capped record is accepted"
