"""Aggregate outcome-store records, whether written singly or summarized.

``metrics_report.report`` uses this module for ``build-limits-metrics``. It
builds the ``cache_outcomes.store`` section, weighting each ``outcome_store``
record by its ``store_events``. It also adds two notices to the document: how
many records have a newer shape than this reader knows, and how far the edges
of a window that holds summaries can be out. The prediction observer reads the
same records for itself, in ``predict.observer_accounting``.
"""

import collections
import typing as typ

from buildlimits.outcome_vocabulary import RECORD_SHAPE

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.metrics_records import Record

_EDGE_NOTE = (
    "if the supervisor summarizes successful operations (the default), summarized "
    "counts belong to the time their summary was written, so each window edge can "
    "be off by up to one summary interval (60 seconds), or by longer after the "
    "journal refused records; a summary not yet written is not counted"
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


def summary_edges(supervisor: cabc.Sequence[Record]) -> dict[str, str]:
    """Say how a window's edges move when the supervisor summarizes.

    A summary is counted whole in the window that holds the time it was
    written, although the operations it stands for ran up to one summary
    interval earlier. A window can also end before the first summary, and the
    journal does not say which mode wrote it, so every window with supervisor
    records carries the note.

    Parameters
    ----------
    supervisor : Sequence[Record]
        The window's supervisor records.

    Returns
    -------
    dict[str, str]
        ``summary_window_note`` when there is any supervisor record.
    """
    return {"summary_window_note": _EDGE_NOTE} if supervisor else {}


def _results(records: cabc.Sequence[Record], field: str) -> dict[str, int]:
    """Count writer operations or reasons by token.

    A summary stands for several operations. A diagnostic stands for none, and
    its reason is still counted once.

    Returns
    -------
    dict[str, int]
        Sorted counts for present tokens.
    """
    counts: collections.Counter[str] = collections.Counter()
    for record in records:
        if field in record.fields:
            events = int(record.fields.get("store_events", "1"))
            if field == "store_reason":
                events = max(events, 1)
            counts[record.fields[field]] += events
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
