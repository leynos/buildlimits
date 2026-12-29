"""Race-boundary tests for kache's bounded event tail."""

import os
import typing as typ
from pathlib import Path

import pytest
from kache_event_fixtures import _append, _event_line, _started_tail
from kache_label_fixtures import format_event_time, make_entry

from buildlimits.kache_file import OSFileReader
from buildlimits.kache_labels import KacheLabels

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _replace_log(log: Path, contents: bytes) -> None:
    """Rotate the log while retaining the old inode under a backup name."""
    log.replace(log.with_suffix(".jsonl.1"))
    log.write_bytes(contents)


def _before_read_open(
    monkeypatch: pytest.MonkeyPatch, log: Path, change: cabc.Callable[[], None]
) -> None:
    """Apply one filesystem change just before opening the log for reading."""
    original_open = os.open

    def intercepted_open(
        path: str | bytes | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        """Restore normal opening before applying the one-shot change.

        Returns
        -------
        int
            The descriptor opened after the simulated race.
        """
        if path == log and flags & os.O_ACCMODE == os.O_RDONLY:
            monkeypatch.setattr(os, "open", original_open)
            change()
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", intercepted_open)


def test_a_rotation_before_open_rewinds_and_withholds_affected_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The opened inode must match the one whose offset the tail trusts."""
    log = tmp_path / "events.jsonl"
    now = 1_800_000_000.0
    first = _event_line(ts=format_event_time(now + 0.25), cache_key=None).encode()
    later = _event_line(ts=format_event_time(now + 0.5), cache_key=None).encode()
    log.write_bytes(b"x" * len(first))
    labels = KacheLabels(log, reader=OSFileReader(), clock=lambda: now, slack=1.0)
    labels.start()
    entry = make_entry("g1", "/out/1", "fixture", "/work")
    labels.compose_and_reserve(
        entry.request.argv, entry.request.env, entry.group_id, entry.request.cwd
    )
    now += 0.5

    _before_read_open(monkeypatch, log, lambda: _replace_log(log, first + later))

    evidence = labels.take("g1", None)

    assert evidence is not None, "the admitted request was collected"
    assert evidence.verdict == "kache_evidence_missing", (
        "rotation makes this request's event history incomplete"
    )
    assert [event.result for event in labels._tail.events] == [
        "hit",
        "hit",
    ], "all replacement-file events remain unclaimed after the gap"
    assert labels._tail.last_gap == pytest.approx(now), (
        "the affected event window crosses the detected rotation"
    )


def test_a_same_file_truncation_before_open_rewinds_and_records_a_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The size of the opened file, not an earlier size, governs its offset."""
    log = tmp_path / "events.jsonl"
    _append(log, _event_line(result="miss"), _event_line(result="miss"))
    tail = _started_tail(log)

    def truncate() -> None:
        """Shrink the original inode in place."""
        log.write_bytes(_event_line(result="local_hit").encode())

    _before_read_open(monkeypatch, log, truncate)
    tail.refresh_events(seen_at=12.0)

    assert tail.counts["resyncs"] == 1, "the same inode shrank behind the cursor"
    assert tail.last_gap == pytest.approx(12.0), "the truncation invalidates the window"
    assert [event.result for event in tail.events] == ["hit"], (
        "the new file contents were read"
    )


def test_a_rotation_after_open_discards_the_stale_file_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A path replaced after open cannot certify the descriptor's old bytes."""
    log = tmp_path / "events.jsonl"
    _append(log, _event_line(result="miss"))
    tail = _started_tail(log)
    _append(log, _event_line(result="local_hit"))
    original_fstat = os.fstat
    rotated = False

    def rotate_after_open(descriptor: int) -> os.stat_result:
        """Replace the path after open and before the descriptor is inspected."""
        nonlocal rotated
        if not rotated:
            rotated = True
            _replace_log(log, (_event_line(result="miss") + _event_line()).encode())
        return original_fstat(descriptor)

    monkeypatch.setattr(os, "fstat", rotate_after_open)

    tail.refresh_events(seen_at=13.0)

    assert rotated, "rotation occurred while the old descriptor was open"
    assert tail.last_gap == pytest.approx(13.0), "the stale read creates a gap"
    assert not tail.events, "bytes from the replaced file were not consumed"
    assert not tail.is_caught_up, "the replacement has not been read yet"

    tail.refresh_events(seen_at=14.0)

    assert tail.is_caught_up, "the replacement file was read from its beginning"
    assert [event.result for event in tail.events] == ["miss", "hit"], (
        "both replacement events arrive on the next refresh"
    )


def test_a_shrink_during_read_discards_bytes_even_with_room_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A short read after truncation is still from an incomplete snapshot."""
    log = tmp_path / "events.jsonl"
    prefix = b"previous log bytes\n"
    first = _event_line(result="local_hit")
    second = _event_line(result="miss")
    log.write_bytes(prefix)
    tail = _started_tail(log)
    _append(log, first, second)
    original_fstat = os.fstat
    shrunk = False

    def shrink_after_snapshot(descriptor: int) -> os.stat_result:
        """Truncate after fstat but leave one whole event beyond the cursor."""
        nonlocal shrunk
        status = original_fstat(descriptor)
        if not shrunk:
            shrunk = True
            with Path.open(log, "r+b") as handle:
                handle.truncate(len(prefix) + len(first))
        return status

    monkeypatch.setattr(os, "fstat", shrink_after_snapshot)

    tail.refresh_events(seen_at=15.0)

    assert shrunk, "the file shrank after its initial size snapshot"
    assert not tail.events, "bytes from the shortened snapshot were discarded"
    assert tail.last_gap == pytest.approx(15.0), "the shrink invalidates the window"
    assert not tail.is_caught_up, "the replacement state needs a new refresh"


@pytest.mark.parametrize("kind", ["fifo", "directory"])
def test_a_non_regular_log_is_rejected_without_a_blocking_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The supported log is regular, so other file types cannot stall a refresh."""
    log = tmp_path / "events.jsonl"
    if kind == "fifo":
        os.mkfifo(log)
    else:
        log.mkdir()
    tail = _started_tail(log)
    original_os_open = os.open
    original_close = os.close
    opened: list[int] = []
    closed: list[int] = []
    original_path_open = Path.open

    def reject_non_regular_open(path: Path, mode: str = "r") -> typ.IO[typ.Any]:
        """Fail promptly if pathlib tries to open a non-regular source."""
        if path == log:
            raise AssertionError("the event reader must use a nonblocking descriptor")
        return original_path_open(path, mode)

    def track_open(
        path: str | bytes | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        """Record the descriptor used for the non-regular source."""
        descriptor = original_os_open(path, flags, mode, dir_fd=dir_fd)
        if path == log:
            opened.append(descriptor)
        return descriptor

    def track_close(descriptor: int) -> None:
        """Record each close while preserving the operating-system action."""
        if descriptor in opened:
            closed.append(descriptor)
        original_close(descriptor)

    monkeypatch.setattr(Path, "open", reject_non_regular_open)
    monkeypatch.setattr(os, "open", track_open)
    monkeypatch.setattr(os, "close", track_close)

    tail.refresh_events(seen_at=16.0)

    assert tail.counts["read_errors"] == 1, "the non-regular source is refused"
    assert tail.last_gap == pytest.approx(16.0), (
        "the unsupported source invalidates the window"
    )
    assert not tail.is_caught_up, "no event evidence came from the non-regular source"
    assert len(opened) == 1, "one descriptor was opened for the unsupported source"
    assert closed == opened, "the descriptor was closed exactly once"
