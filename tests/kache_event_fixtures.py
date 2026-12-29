"""Shared kache event-log builders for tail tests."""

import json
import typing as typ

from buildlimits.kache_events import EventTail

if typ.TYPE_CHECKING:
    from pathlib import Path

_LINE = {
    "ts": "2026-12-11T12:00:16.142924671Z",
    "crate_name": "fixture",
    "result": "local_hit",
    "cache_key": "abc",
}


def _event_line(**changes: object) -> str:
    """Return one event line, with the given fields replaced or removed.

    Returns
    -------
    str
        The serialized event with one trailing newline.
    """
    document = {**_LINE, **changes}
    return json.dumps({k: v for k, v in document.items() if v is not None}) + "\n"


def _append(path: Path, *lines: str) -> None:
    """Append whole lines the way kache does."""
    with path.open("a", encoding="utf-8") as handle:
        handle.writelines(lines)


def _started_tail(path: Path) -> EventTail:
    """Anchor a default tail before appending controlled event evidence.

    Returns
    -------
    EventTail
        A reader anchored at the current end of the fixture log.
    """
    tail = EventTail(path)
    tail.start()
    return tail


def _append_and_read(tail: EventTail, path: Path, *lines: str) -> None:
    """Append fixture records and refresh the tail through its public command."""
    _append(path, *lines)
    tail.read_new()
