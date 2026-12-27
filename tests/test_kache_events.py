"""The bounded, resyncing tail of kache's ``events.jsonl`` (ADR 014 D8)."""

import json
import os
import tempfile
import typing as typ
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from buildlimits.kache_events import EventTail, parse_event

if typ.TYPE_CHECKING:
    from buildlimits.kache_join import KacheEvent

_LINE = {
    "ts": "2026-12-11T12:00:16.142924671Z",
    "crate_name": "fixture",
    "result": "local_hit",
    "cache_key": "abc",
}


def _event_line(**changes: object) -> str:
    """Return one event line, with the given fields replaced or removed."""
    document = {**_LINE, **changes}
    return json.dumps({k: v for k, v in document.items() if v is not None}) + "\n"


def _append(path: Path, *lines: str) -> None:
    """Append whole lines the way kache does."""
    with path.open("a", encoding="utf-8") as handle:
        handle.writelines(lines)


def _names(events: tuple[KacheEvent, ...]) -> list[str]:
    """Return the result of each buffered event, in order."""
    return [event.result for event in events]


def test_an_event_line_is_read_as_name_result_and_time() -> None:
    """A well-formed line becomes one event with an epoch time."""
    event = parse_event(_event_line(rebuilt_paths=["/o/libx.rlib"]))
    assert event is not None, (
        "A well-formed line becomes one event with an epoch time (check 1)"
    )
    assert (event.crate_name, event.result, event.cache_key) == (
        "fixture",
        "local_hit",
        "abc",
    ), "A well-formed line becomes one event with an epoch time (check 2)"
    assert event.out_paths == ("/o/libx.rlib",), (
        "A well-formed line becomes one event with an epoch time (check 3)"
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


@pytest.mark.parametrize("field", ["result", "ts"])
def test_an_event_missing_a_field_is_kept_but_unmappable(field: str) -> None:
    """A named crate without a result or time still blocks a guessed label."""
    event = parse_event(_event_line(**{field: None}), seen_at=500.0)
    assert event is not None, (
        "A named crate without a result or time still blocks a guessed label (check 1)"
    )
    assert event.result not in {"local_hit", "remote_hit", "miss"}, (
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
    original_stat = Path.stat

    def deny_log_stat(path: Path) -> os.stat_result:
        """Deny only the initial stat of the event log."""
        if path == log:
            raise PermissionError("fixture denial")
        return original_stat(path)

    monkeypatch.setattr(Path, "stat", deny_log_stat)

    tail = EventTail(log)

    assert tail.counts["read_errors"] == 1, "the anchor failure is counted once"


def test_the_tail_starts_at_the_end_of_an_existing_log(tmp_path: Path) -> None:
    """History from before the supervisor started is nobody's evidence."""
    log = tmp_path / "events.jsonl"
    _append(log, _event_line(result="miss"))
    tail = EventTail(log)
    _append(log, _event_line(result="local_hit"))
    tail.read_new()
    assert _names(tail.events) == ["local_hit"], "only what arrived afterwards"


def test_the_tail_reads_a_log_created_after_it_started_from_the_top(
    tmp_path: Path,
) -> None:
    """Kache creates the log lazily, so the first event must not be skipped."""
    log = tmp_path / "events.jsonl"
    tail = EventTail(log)
    tail.read_new()
    assert not tail.events, "no file, no events"
    _append(log, _event_line(result="miss"), _event_line(result="local_hit"))
    tail.read_new()
    assert _names(tail.events) == ["miss", "local_hit"], (
        "Kache creates the log lazily, so the first event must not be skipped"
    )


def test_the_tail_never_rereads_what_it_has_consumed(tmp_path: Path) -> None:
    """A second refresh adds only the new lines."""
    log = tmp_path / "events.jsonl"
    tail = EventTail(log)
    _append(log, _event_line(result="miss"))
    tail.read_new()
    first_offset = tail.offset
    tail.read_new()
    _append(log, _event_line(result="local_hit"))
    tail.read_new()
    assert _names(tail.events) == ["miss", "local_hit"], (
        "A second refresh adds only the new lines (check 1)"
    )
    assert tail.offset > first_offset, (
        "A second refresh adds only the new lines (check 2)"
    )


def test_a_partial_last_line_waits_for_its_newline(tmp_path: Path) -> None:
    """A write kache has not finished is not an event yet, and is not lost."""
    log = tmp_path / "events.jsonl"
    tail = EventTail(log)
    whole = _event_line(result="local_hit")
    _append(log, whole[:20])
    tail.read_new()
    assert not tail.events, (
        "A write kache has not finished is not an event yet, and is not lost (check 1)"
    )
    _append(log, whole[20:])
    tail.read_new()
    assert _names(tail.events) == ["local_hit"], (
        "A write kache has not finished is not an event yet, and is not lost (check 2)"
    )
    assert tail.counts["malformed"] == 0, (
        "A write kache has not finished is not an event yet, and is not lost (check 3)"
    )


def test_malformed_lines_are_counted_and_skipped(tmp_path: Path) -> None:
    """Garbage between events costs the garbage only."""
    log = tmp_path / "events.jsonl"
    tail = EventTail(log)
    _append(log, "garbage\n", _event_line(result="miss"), "{}\n")
    tail.read_new()
    assert _names(tail.events) == ["miss"], (
        "Garbage between events costs the garbage only (check 1)"
    )
    assert tail.counts["malformed"] == 2, (
        "Garbage between events costs the garbage only (check 2)"
    )


def test_a_truncated_log_is_read_again_from_the_top(tmp_path: Path) -> None:
    """A log that shrank was replaced, so the offset no longer means anything."""
    log = tmp_path / "events.jsonl"
    tail = EventTail(log)
    _append(log, _event_line(result="miss"), _event_line(result="miss"))
    tail.read_new()
    log.write_text(_event_line(result="local_hit"), encoding="utf-8")
    tail.read_new()
    assert _names(tail.events)[-1] == "local_hit", (
        "A log that shrank was replaced, so the offset no longer means anything (check 1)"
    )
    assert tail.counts["resyncs"] == 1, (
        "A log that shrank was replaced, so the offset no longer means anything (check 2)"
    )


def test_a_rotated_log_is_followed_by_inode(tmp_path: Path) -> None:
    """A new file at the old path is a new log, however large it has grown."""
    log = tmp_path / "events.jsonl"
    tail = EventTail(log)
    _append(log, _event_line(result="miss"))
    tail.read_new()
    log.replace(tmp_path / "events.jsonl.1")
    _append(log, _event_line(result="local_hit"), _event_line(result="local_hit"))
    tail.read_new()
    assert _names(tail.events) == ["miss", "local_hit", "local_hit"], (
        "A new file at the old path is a new log, however large it has grown (check 1)"
    )
    assert tail.counts["resyncs"] == 1, (
        "A new file at the old path is a new log, however large it has grown (check 2)"
    )


def test_the_read_per_refresh_is_bounded(tmp_path: Path) -> None:
    """A flood is consumed over several refreshes, and the tail says it lags."""
    log = tmp_path / "events.jsonl"
    tail = EventTail(log, max_read=512)
    _append(log, *[_event_line(result="local_hit")] * 40)
    tail.read_new()
    assert not tail.is_caught_up, "more remains than one bounded read"
    assert len(tail.events) < 40, (
        "A flood is consumed over several refreshes, and the tail says it lags (check 1)"
    )
    for _ in range(100):
        tail.read_new()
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
    tail = EventTail(log, max_events=3)
    _append(
        log, *[_event_line(result="local_hit", crate_name=f"c{i}") for i in range(5)]
    )
    tail.read_new(seen_at=12.0)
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
    tail = EventTail(log, max_line=200)
    _append(log, "x" * 5000 + "\n", _event_line(result="miss"))
    tail.read_new()
    assert _names(tail.events) == ["miss"], (
        "A line past the cap is garbage, and does not poison the lines after it (check 1)"
    )
    assert tail.counts["malformed"] == 1, (
        "A line past the cap is garbage, and does not poison the lines after it (check 2)"
    )


def test_claiming_and_pruning_account_for_every_event(tmp_path: Path) -> None:
    """Claimed events leave quietly; unclaimed ones are counted as they expire."""
    log = tmp_path / "events.jsonl"
    tail = EventTail(log)
    _append(
        log,
        _event_line(ts="2026-12-11T12:00:01Z"),
        _event_line(ts="2026-12-11T12:00:02Z"),
        _event_line(ts="2026-12-11T12:00:30Z"),
    )
    tail.read_new()
    first, _second, third = tail.events
    tail.claim((first,))
    tail.prune_before(first.at + 10)
    assert tail.events == (third,), (
        "Claimed events leave quietly; unclaimed ones are counted as they expire"
    )
    assert tail.counts["unclaimed"] == 1, "only the second was never anybody's"


@given(st.lists(st.integers(min_value=0, max_value=9), min_size=1, max_size=20))
def test_generated_tail_operations_preserve_bounds_and_accounting(
    batches: list[int],
) -> None:
    """Generated append/read/claim/prune sequences preserve tail contracts."""
    with tempfile.TemporaryDirectory() as directory:
        log = Path(directory) / "events.jsonl"
        log.touch()
        max_read = 512
        max_events = 5
        tail = EventTail(log, max_read=max_read, max_events=max_events)
        claimed = 0
        next_key = 0

        def read_once() -> None:
            """Apply one refresh and check its byte and buffer bounds."""
            before = tail.offset
            tail.read_new(seen_at=float(next_key))
            assert tail.offset - before <= max_read, "one refresh stays byte-bounded"
            assert len(tail.events) <= max_events, "the buffer stays event-bounded"

        for batch_size in batches:
            _append(
                log,
                *[
                    _event_line(cache_key=f"key-{next_key + index}")
                    for index in range(batch_size)
                ],
            )
            next_key += batch_size
            read_once()
            for _ in range(20):
                if tail.is_caught_up:
                    break
                read_once()
            assert tail.is_caught_up, "the generated batch is drained by bounded reads"

            to_claim = tail.events[: min(batch_size % 3, len(tail.events))]
            tail.claim(to_claim)
            claimed += len(to_claim)
            tail.prune_before(float("inf"))
            assert not tail.events, "pruning removes the rest of the batch"

        assert tail.counts["events"] == (
            tail.counts["overflow"] + tail.counts["unclaimed"] + claimed
        ), "each parsed event was claimed, overflowed or pruned once"


def test_an_unreadable_log_is_counted_and_yields_nothing(tmp_path: Path) -> None:
    """A read error leaves no events, never a guessed one."""
    log = tmp_path / "events.jsonl"
    tail = EventTail(log)
    log.mkdir()
    tail.read_new(seen_at=12.0)
    assert not tail.is_caught_up, "the previous cursor proves nothing"
    assert tail.last_gap == pytest.approx(12), "read errors invalidate concurrent joins"
    assert not tail.events, (
        "A read error leaves no events, never a guessed one (check 1)"
    )
    assert tail.counts["read_errors"] == 1, (
        "A read error leaves no events, never a guessed one (check 2)"
    )
