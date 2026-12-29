"""Pure decoding of bounded kache event records."""

import datetime as dt
import json
import re
import typing as typ

from buildlimits.kache_directory import output_directory
from buildlimits.kache_join import KacheEvent

if typ.TYPE_CHECKING:
    from buildlimits.kache_values import EventKind

_UNMAPPED: EventKind = "unmapped"
_FRACTION = re.compile(r"(\.\d{6})\d+")


def _epoch(text: object) -> float | None:
    """Read an RFC 3339 time, discarding nanoseconds Python cannot hold.

    Returns
    -------
    float | None
        Seconds since the epoch, or ``None`` when the text is not a time.
    """
    if not isinstance(text, str):
        return None
    try:
        return dt.datetime.fromisoformat(_FRACTION.sub(r"\1", text)).timestamp()
    except ValueError, RecursionError:
        return None


def _unmapped_without_name(
    document: dict[str, object], *, seen_at: float
) -> KacheEvent | None:
    """Keep an unnamed event-shaped record as unmapped evidence.

    Returns
    -------
    KacheEvent | None
        The unmapped event when the object has a result or timestamp, or
        ``None`` when it is not event-shaped.

    Examples
    --------
    >>> _unmapped_without_name({"result": "hit"}, seen_at=2.0).result
    'unmapped'
    >>> _unmapped_without_name({}, seen_at=2.0) is None
    True
    """
    if "ts" not in document and "result" not in document:
        return None
    moment = _epoch(document.get("ts"))
    return KacheEvent("", _UNMAPPED, seen_at if moment is None else moment, (), None)


def _result_kind(value: object) -> EventKind:
    """Translate a wire result word into the closed domain vocabulary.

    Returns
    -------
    EventKind
        One of the three classifications accepted by the pure join.
    """
    if isinstance(value, str) and value in {"local_hit", "remote_hit"}:
        return "hit"
    if value == "miss":
        return "miss"
    return "unmapped"


def parse_event(line: str, *, seen_at: float = 0.0) -> KacheEvent | None:
    """Read one event-shaped JSON object, or ``None`` for a non-event line.

    An event without a crate name, or one that lacks a readable result or time,
    is kept with the result ``unmapped``. The join can then withhold a result
    without silently treating an observed event as if no event had arrived.

    Parameters
    ----------
    line : str
        One line of the log.
    seen_at : float
        The time to use when the event carries none.

    Returns
    -------
    KacheEvent | None
        The event, or ``None`` for an unjoinable line.

    Examples
    --------
    >>> line = '{"crate_name": "c", "result": "miss", "ts": "2026-01-01T00:00:00Z"}'
    >>> parse_event(line).result
    'miss'
    >>> parse_event("not json") is None
    True
    """
    try:
        document = json.loads(line)
    except ValueError, RecursionError:
        return None
    if not isinstance(document, dict):
        return None
    name = document.get("crate_name")
    if not isinstance(name, str) or not name:
        return _unmapped_without_name(document, seen_at=seen_at)
    result = document.get("result")
    moment = _epoch(document.get("ts"))
    paths = document.get("rebuilt_paths")
    key = document.get("cache_key")
    return KacheEvent(
        name,
        _result_kind(result) if moment is not None else _UNMAPPED,
        seen_at if moment is None else moment,
        tuple(p for p in paths if isinstance(p, str))
        if isinstance(paths, list)
        else (),
        key if isinstance(key, str) else None,
        tuple(
            output_directory(path, is_file=True)
            for path in paths
            if isinstance(path, str)
        )
        if isinstance(paths, list)
        else (),
    )
