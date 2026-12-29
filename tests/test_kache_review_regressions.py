"""Regressions for bounded event framing and output identity."""

import os
from pathlib import Path

import kache_event_fixtures as fixtures
import pytest

from buildlimits.kache_directory import output_directory
from buildlimits.kache_event_parser import parse_event
from buildlimits.kache_events import EventTail, TailLimits
from buildlimits.kache_file import OSFileReader


def test_parser_translates_rebuilt_paths_to_normalized_directories() -> None:
    """The adapter translates filesystem paths before they enter the domain."""
    event = parse_event(
        '{"crate_name":"fixture","result":"miss",'
        '"ts":"2026-01-01T00:00:00Z",'
        '"rebuilt_paths":["/libx.rlib","/o1//libx.rlib"]}'
    )
    assert event is not None, "the event can be parsed"
    assert event.out_paths == ("/libx.rlib", "/o1//libx.rlib"), (
        "raw paths remain available"
    )
    assert event.out_directories == ("/", "/o1"), (
        "parents are normalized at the boundary"
    )


def test_translated_directories_drive_pure_assignment() -> None:
    """A miss matches only its already translated output directory."""
    from buildlimits.kache_assignment import is_ours
    from buildlimits.kache_join import AdmittedRequest, KacheEvent

    request = AdmittedRequest("g", "fixture", output_directory("/o1"), 1.0, 2.0)
    matching = KacheEvent(
        "fixture", "miss", 1.5, ("/o1//lib.rlib",), None, (output_directory("/o1"),)
    )
    other = KacheEvent(
        "fixture", "miss", 1.5, ("/else/lib.rlib",), None, (output_directory("/else"),)
    )
    assert is_ours(request, matching), "translated matching parent is accepted"
    assert not is_ours(request, other), "different translated parent is rejected"


def test_nested_json_is_missing_evidence() -> None:
    """Malformed nesting cannot escape into group completion."""
    assert parse_event("[" * 20000 + "0" + "]" * 20000) is None, "deep JSON is rejected"


def test_split_overlong_line_counts_once(tmp_path: Path) -> None:
    """A discarded line stays discarded until its terminating newline."""
    path = tmp_path / "events.jsonl"
    tail = fixtures._started_tail(path, TailLimits(max_line=200))
    path.write_bytes(b"x" * 201)
    tail.refresh_events()
    with path.open("ab") as stream:
        stream.write(b"x" * 220 + b"\n" + fixtures._event_line().encode())
    tail.refresh_events()
    assert tail.counts["malformed"] == 1, "one physical overlong line is one error"
    assert len(tail.events) == 1, "the following valid event survives"


def test_event_queries_do_not_mutate_tail(tmp_path: Path) -> None:
    """Repeated reads preserve buffered evidence and its counters."""
    path = tmp_path / "events.jsonl"
    tail = fixtures._tail_with_lines(path, fixtures._event_line())
    before = (tail.events, tail.counts.copy(), tail.offset, tail.last_gap)
    queried = tail.events
    assert (queried, tail.counts, tail.offset, tail.last_gap) == before, (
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
    tail = EventTail(path, reader=DeniedReader())
    tail.start()
    result = tail.refresh_events()
    assert result.has_read_error, "the caller receives the failed read outcome"
    assert not result.is_caught_up, "failed evidence cannot be treated as complete"


def test_exact_line_cap_waits_for_newline(tmp_path: Path) -> None:
    """A complete event at the byte cap survives a delayed newline."""
    path = tmp_path / "events.jsonl"
    raw = fixtures._event_line().rstrip("\n").encode()
    tail = EventTail(path, reader=OSFileReader(), limits=TailLimits(max_line=len(raw)))
    tail.start()
    path.write_bytes(raw)
    tail.refresh_events()
    assert tail.counts["malformed"] == 0, "the cap itself is valid"
    with path.open("ab") as stream:
        stream.write(b"\n")
    tail.refresh_events()
    assert len(tail.events) == 1, "the completed capped record is accepted"


def test_valid_event_after_nested_json_line_survives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decoder recursion refusal leaves a gap and preserves following evidence."""
    import json

    from buildlimits import kache_event_parser

    nested = "[" * 1000 + "0" + "]" * 1000
    decode = json.loads
    refused: list[str] = []

    def refuse_nested(line: str) -> object:
        """Model a decoder recursion limit for exactly the nested fixture.

        Returns
        -------
        object
            The real decoder result for every other line.
        """
        if line == nested:
            refused.append(line)
            raise RecursionError("decoder nesting limit")
        return decode(line)

    path = tmp_path / "events.jsonl"
    path.touch()
    tail = fixtures._started_tail(path)
    monkeypatch.setattr(kache_event_parser.json, "loads", refuse_nested)
    path.write_text(nested + "\n" + fixtures._event_line())
    tail.refresh_events(seen_at=42.5)
    assert refused == [nested], "the decoder RecursionError path was exercised once"
    assert tail.counts["malformed"] == 1, "the refused line is counted once"
    assert [event.result for event in tail.events] == ["hit"], (
        "the real decoder retains the following valid event"
    )
    assert tail.last_gap == pytest.approx(42.5), (
        "the decoder refusal invalidates this exact sample"
    )
