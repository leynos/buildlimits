"""Shared kache event-log builders for tail tests."""

import json
import typing as typ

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
