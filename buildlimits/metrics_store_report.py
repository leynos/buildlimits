"""Aggregate outcome-store records, whether written singly or summarized."""

import collections
import typing as typ

from buildlimits.outcome_vocabulary import RECORD_SHAPE

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.metrics_records import Record

_SUMMARY_FIELDS = frozenset({"record_shape", "scope_placements", "selections"})
_EDGE_NOTE = (
    "summarized counts belong to the time their summary was written, so each "
    "window edge can be off by up to one summary interval (60 seconds), or by "
    "longer after the journal refused records; a summary not yet written is "
    "not counted"
)


def store_section(store_records: cabc.Sequence[Record]) -> dict[str, object]:
    """Summarize store operations, reasons and persisted record totals.

    ``appended`` counts an ``append`` result only. A compaction reports the
    rows it retained and a seal the rows it released, but neither wrote a row
    the store did not already hold, so summing every operation's
    ``store_records`` would report one row several times over and call the
    total an append count. The per-operation counts stay beside it so the
    retained and released figures are not lost.

    Parameters
    ----------
    store_records : Sequence[Record]
        The window's ``outcome_store`` records.

    Returns
    -------
    dict[str, object]
        Store operation and reason counts, with appended rows and discards.
    """
    appends = tuple(
        record
        for record in store_records
        if record.fields.get("store_operation") == "append"
    )
    return {
        "operations": _results(store_records, "store_operation"),
        "reasons": _results(store_records, "store_reason"),
        "appended": field_total(appends, "store_records"),
        "discarded": field_total(store_records, "store_discarded"),
    }


def newer_shapes(records: cabc.Sequence[Record]) -> dict[str, int]:
    """Flag records laid out by a newer supervisor than this reader knows.

    Parameters
    ----------
    records : Sequence[Record]
        Every record in the window.

    Returns
    -------
    dict[str, int]
        ``newer_shape_records`` when there are any, so the totals may be low.
    """
    newer = sum(
        int(record.fields.get("record_shape", "0")) > RECORD_SHAPE for record in records
    )
    return {"newer_shape_records": newer} if newer else {}


def summary_edges(records: cabc.Sequence[Record]) -> dict[str, str]:
    """Say how a window's edges move when it holds summarized counts.

    A summary is counted whole in the window that holds the time it was
    written, although the operations it stands for ran up to one summary
    interval earlier.

    Parameters
    ----------
    records : Sequence[Record]
        Every record in the window.

    Returns
    -------
    dict[str, str]
        ``summary_window_note`` when any record is a summary.
    """
    is_summarized = any(
        not _SUMMARY_FIELDS.isdisjoint(record.fields) for record in records
    )
    return {"summary_window_note": _EDGE_NOTE} if is_summarized else {}


def _results(records: cabc.Sequence[Record], field: str) -> dict[str, int]:
    """Count writer results by token; a summary stands for several of them.

    Returns
    -------
    dict[str, int]
        Sorted counts for present tokens.
    """
    counts: collections.Counter[str] = collections.Counter()
    for record in records:
        if field in record.fields:
            counts[record.fields[field]] += int(record.fields.get("store_events", "1"))
    return dict(sorted(counts.items()))


def field_total(records: cabc.Sequence[Record], name: str) -> int:
    """Sum one integer field across records.

    Parameters
    ----------
    records : Sequence[Record]
        Validated records.
    name : str
        The integer field to add up.

    Returns
    -------
    int
        The field total, treating a missing value as zero.
    """
    return sum(int(record.fields.get(name, "0")) for record in records)
