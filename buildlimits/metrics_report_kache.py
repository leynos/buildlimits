"""Build the kache evidence section from event-tail counters (ADR 014).

The :func:`kache_section` function supplies the ``kache_evidence`` object that
:mod:`buildlimits.metrics_report` includes in its outcome report. It totals
unclaimed events, malformed lines, log resyncs, buffer overflows and read
errors from ``outcome_reading`` records; it does not interpret cache outcomes.
"""

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.metrics_query import Record

_FIELDS = {
    "unclaimed": "kache_events_unclaimed",
    "malformed": "kache_events_malformed",
    "resyncs": "kache_log_resyncs",
    "overflow": "kache_events_overflow",
    "read_errors": "kache_log_read_errors",
}
"""Each report key and the closed ``outcome_reading`` field that feeds it."""


def kache_section(reading_records: cabc.Sequence[Record]) -> dict[str, object]:
    """Wrap the tail counters under their report key, or add nothing.

    Parameters
    ----------
    reading_records : Sequence[Record]
        The window's ``outcome_reading`` records.

    Returns
    -------
    dict[str, object]
        ``{"kache_evidence": {...}}`` with the interval totals of events nobody
        claimed, lines that could not be read, log resyncs, buffer overflows and
        read errors; empty when no record carries any of them.

    Examples
    --------
    >>> kache_section(())
    {}
    """
    if not any(
        name in record.fields for record in reading_records for name in _FIELDS.values()
    ):
        return {}
    totals: dict[str, int] = dict.fromkeys(_FIELDS, 0)
    invalid_fields = 0
    for record in reading_records:
        for key, name in _FIELDS.items():
            try:
                value = int(record.fields.get(name, "0"))
            except ValueError:
                invalid_fields += 1
                continue
            totals[key] += value
    if invalid_fields:
        totals["invalid_fields"] = invalid_fields
    return {"kache_evidence": totals}
