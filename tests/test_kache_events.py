"""The bounded, resyncing tail of kache's ``events.jsonl`` (ADR 014 D8)."""

import os
import typing as typ
from pathlib import Path

import pytest
from kache_event_fixtures import _append, _append_and_read, _event_line, _started_tail

from buildlimits.kache_event_parser import parse_event
from buildlimits.kache_events import EventTail, TailLimits
from buildlimits.kache_file import OSFileReader

if typ.TYPE_CHECKING:
    from buildlimits.kache_join import KacheEvent


def _names(events: tuple[KacheEvent, ...]) -> list[str]:
    """Return the result of each buffered event, in order."""
    return [event.result for event in events]


def test_an_event_line_is_read_as_name_result_and_time() -> None:
    """A well-formed line becomes one event with an epoch time."""
    event = parse_event(_event_line(rebuilt_paths=["/o/libx.rlib"]))
    assert event is not None, (
        "A well-formed line becomes one event with an epoch time (check 1)"
    )
    assert (event.crate_name, event.result) == ("fixture", "hit"), (
        "A well-formed line becomes one event with an epoch time (check 2)"
    )
    assert event.out_directories == ("/o",), (
        "rebuilt paths are translated before entering the domain (check 3)"
    )
    assert not hasattr(event, "out_paths") and not hasattr(event, "cache_key"), (
        "wire paths and keys stay outside the domain event"
    )
    assert event.at == pytest.approx(1796990416.1429, abs=1e-3), (
        "A well-formed line becomes one event with an epoch time (check 4)"
    )


@pytest.mark.parametrize(
    "text",
    ["", "not json\n", "[1, 2]\n"],
    ids=["empty", "garbage", "array"],
)
def test_non_json_and_non_object_lines_are_not_events(text: str) -> None:
    """Only a decoded JSON object can be an event."""
    assert parse_event(text) is None, "unjoinable lines are not events"


@pytest.mark.parametrize("name", [None, "", 42], ids=["absent", "empty", "wrong-type"])
def test_an_event_without_a_crate_name_is_unmapped(name: object) -> None:
    """A valid event without its crate stays visible but cannot name a result."""
    event = parse_event(_event_line(crate_name=name), seen_at=500.0)
    assert event is not None, "the log contains a JSON event"
    assert not event.crate_name, "the missing identity remains explicit"
    assert event.result == "unmapped", "no request gets a guessed cache result"
    assert event.at == pytest.approx(1796990416.142924, abs=1e-6), (
        "a readable timestamp remains available to bound candidate windows"
    )


@pytest.mark.parametrize("result", ["error", "skip", "uncacheable", [], 4])
def test_other_wire_results_are_unmapped(result: object) -> None:
    """Only hit and miss wire words enter the domain vocabulary."""
    event = parse_event(_event_line(result=result))
    assert event is not None, "the JSON object remains observable"
    assert event.result == "unmapped", "unknown wire words cannot enter the join"


@pytest.mark.parametrize("field", ["result", "ts"])
def test_an_event_missing_a_field_is_kept_but_unmappable(field: str) -> None:
    """A named crate without a result or time still blocks a guessed label."""
    event = parse_event(_event_line(**{field: None}), seen_at=500.0)
    assert event is not None, (
        "A named crate without a result or time still blocks a guessed label (check 1)"
    )
    assert event.result == "unmapped", (
        "A named crate without a result or time still blocks a guessed label (check 2)"
    )
    expected_at = 500.0 if field == "ts" else 1796990416.142924
    assert event.at == pytest.approx(expected_at, abs=1e-6), (
        "A named crate without a result or time still blocks a guessed label (check 3)"
    )


def test_an_event_tail_counts_an_anchor_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An inaccessible initial log is visible in the evidence counters."""
    log = tmp_path / "events.jsonl"
    original_stat = OSFileReader.stat

    def deny_log_stat(path: Path) -> os.stat_result:
        """Deny only the initial stat of the event log."""
        if path == log:
            raise PermissionError("fixture denial")
        return original_stat(path)

    monkeypatch.setattr(OSFileReader, "stat", staticmethod(deny_log_stat))

    tail = _started_tail(log)

    assert tail.counts["read_errors"] == 1, "the anchor failure is counted once"


def test_the_tail_starts_at_the_end_of_an_existing_log(tmp_path: Path) -> None:
    """History from before the supervisor started is nobody's evidence."""
    log = tmp_path / "events.jsonl"
    _append(log, _event_line(result="miss"))
    tail = _started_tail(log)
    _append_and_read(tail, log, _event_line(result="local_hit"))
    assert _names(tail.events) == ["hit"], "only what arrived afterwards"


def test_the_tail_reads_a_log_created_after_it_started_from_the_top(
    tmp_path: Path,
) -> None:
    """Kache creates the log lazily, so the first event must not be skipped."""
    log = tmp_path / "events.jsonl"
    tail = _started_tail(log)
    tail.refresh_events()
    assert not tail.events, "no file, no events"
    _append_and_read(
        tail, log, _event_line(result="miss"), _event_line(result="local_hit")
    )
    assert _names(tail.events) == ["miss", "hit"], (
        "Kache creates the log lazily, so the first event must not be skipped"
    )


def test_the_tail_never_rereads_what_it_has_consumed(tmp_path: Path) -> None:
    """A second refresh adds only the new lines."""
    log = tmp_path / "events.jsonl"
    tail = _started_tail(log)
    _append_and_read(tail, log, _event_line(result="miss"))
    first_offset = tail.offset
    tail.refresh_events()
    _append_and_read(tail, log, _event_line(result="local_hit"))
    assert _names(tail.events) == ["miss", "hit"], (
        "A second refresh adds only the new lines (check 1)"
    )
    assert tail.offset > first_offset, (
        "A second refresh adds only the new lines (check 2)"
    )


def test_a_partial_last_line_waits_for_its_newline(tmp_path: Path) -> None:
    """A write kache has not finished is not an event yet, and is not lost."""
    log = tmp_path / "events.jsonl"
    tail = _started_tail(log)
    whole = _event_line(result="local_hit")
    _append_and_read(tail, log, whole[:20])
    assert not tail.events, (
        "A write kache has not finished is not an event yet, and is not lost (check 1)"
    )
    _append_and_read(tail, log, whole[20:])
    assert _names(tail.events) == ["hit"], (
        "A write kache has not finished is not an event yet, and is not lost (check 2)"
    )
    assert tail.counts["malformed"] == 0, (
        "A write kache has not finished is not an event yet, and is not lost (check 3)"
    )


def test_malformed_lines_are_counted_and_skipped(tmp_path: Path) -> None:
    """Garbage between events costs the garbage only."""
    log = tmp_path / "events.jsonl"
    tail = _started_tail(log)
    _append_and_read(tail, log, "garbage\n", _event_line(result="miss"), "{}\n")
    assert _names(tail.events) == ["miss"], (
        "Garbage between events costs the garbage only (check 1)"
    )
    assert tail.counts["malformed"] == 2, (
        "Garbage between events costs the garbage only (check 2)"
    )


def test_a_truncated_log_is_read_again_from_the_top(tmp_path: Path) -> None:
    """A log that shrank was replaced, so the offset no longer means anything."""
    log = tmp_path / "events.jsonl"
    tail = _started_tail(log)
    _append_and_read(tail, log, _event_line(result="miss"), _event_line(result="miss"))
    log.write_text(_event_line(result="local_hit"), encoding="utf-8")
    tail.refresh_events()
    assert _names(tail.events)[-1] == "hit", (
        "A log that shrank was replaced, so the offset no longer means anything (check 1)"
    )
    assert tail.counts["resyncs"] == 1, (
        "A log that shrank was replaced, so the offset no longer means anything (check 2)"
    )


def test_a_rotated_log_is_followed_by_inode(tmp_path: Path) -> None:
    """A new file at the old path is a new log, however large it has grown."""
    log = tmp_path / "events.jsonl"
    tail = _started_tail(log)
    _append_and_read(tail, log, _event_line(result="miss"))
    log.replace(tmp_path / "events.jsonl.1")
    _append_and_read(
        tail, log, _event_line(result="local_hit"), _event_line(result="local_hit")
    )
    assert _names(tail.events) == ["miss", "hit", "hit"], (
        "A new file at the old path is a new log, however large it has grown (check 1)"
    )
    assert tail.counts["resyncs"] == 1, (
        "A new file at the old path is a new log, however large it has grown (check 2)"
    )


def test_the_read_per_refresh_is_bounded(tmp_path: Path) -> None:
    """A flood is consumed over several refreshes, and the tail says it lags."""
    log = tmp_path / "events.jsonl"
    tail = EventTail(log, reader=OSFileReader(), limits=TailLimits(max_read=512))
    tail.start()
    _append_and_read(tail, log, *[_event_line(result="local_hit")] * 40)
    assert not tail.is_caught_up, "more remains than one bounded read"
    assert len(tail.events) < 40, (
        "A flood is consumed over several refreshes, and the tail says it lags (check 1)"
    )
    for _ in range(100):
        tail.refresh_events()
        if tail.is_caught_up:
            break
    assert tail.is_caught_up, (
        "A flood is consumed over several refreshes, and the tail says it lags (check 2)"
    )
    assert len(tail.events) == 40, (
        "A flood is consumed over several refreshes, and the tail says it lags (check 3)"
    )


def test_the_buffer_is_bounded_and_counts_what_it_drops(tmp_path: Path) -> None:
    """Unclaimed events cannot grow without limit."""
    log = tmp_path / "events.jsonl"
    tail = EventTail(log, reader=OSFileReader(), limits=TailLimits(max_events=3))
    tail.start()
    _append(log, *[_event_line(result="hit", crate_name=f"c{i}") for i in range(5)])
    tail.refresh_events(seen_at=12.0)
    assert tail.last_gap == pytest.approx(12), "overflow invalidates concurrent joins"
    assert [event.crate_name for event in tail.events] == ["c2", "c3", "c4"], (
        "Unclaimed events cannot grow without limit (check 1)"
    )
    assert tail.counts["overflow"] == 2, (
        "Unclaimed events cannot grow without limit (check 2)"
    )


def test_an_overlong_line_is_dropped_whole(tmp_path: Path) -> None:
    """A line past the cap is garbage, and does not poison the lines after it."""
    log = tmp_path / "events.jsonl"
    tail = _started_tail(log, TailLimits(max_line=200))
    _append_and_read(tail, log, "x" * 5000 + "\n", _event_line(result="miss"))
    assert _names(tail.events) == ["miss"], (
        "A line past the cap is garbage, and does not poison the lines after it (check 1)"
    )
    assert tail.counts["malformed"] == 1, (
        "A line past the cap is garbage, and does not poison the lines after it (check 2)"
    )


def test_claiming_and_pruning_account_for_every_event(tmp_path: Path) -> None:
    """Claimed events leave quietly; unclaimed ones are counted as they expire."""
    log = tmp_path / "events.jsonl"
    tail = _started_tail(log)
    _append_and_read(
        tail,
        log,
        _event_line(ts="2026-12-11T12:00:01Z"),
        _event_line(ts="2026-12-11T12:00:02Z"),
        _event_line(ts="2026-12-11T12:00:30Z"),
    )
    first, _second, third = tail.events
    tail.claim((first,))
    tail.prune_before(first.at + 10)
    assert tail.events == (third,), (
        "Claimed events leave quietly; unclaimed ones are counted as they expire"
    )
    assert tail.counts["unclaimed"] == 1, "only the second was never anybody's"


def test_an_unreadable_log_is_counted_and_yields_nothing(tmp_path: Path) -> None:
    """A read error leaves no events, never a guessed one."""
    log = tmp_path / "events.jsonl"
    tail = _started_tail(log)
    log.mkdir()
    tail.refresh_events(seen_at=12.0)
    assert not tail.is_caught_up, "the previous cursor proves nothing"
    assert tail.last_gap == pytest.approx(12), "read errors invalidate concurrent joins"
    assert not tail.events, (
        "A read error leaves no events, never a guessed one (check 1)"
    )
    assert tail.counts["read_errors"] == 1, (
        "A read error leaves no events, never a guessed one (check 2)"
    )
