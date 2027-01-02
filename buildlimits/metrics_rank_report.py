"""Total the ranking fallbacks and report faults a window saw.

``metrics_report.report`` adds the ``ranking`` section built here to the
document that ``build-limits-metrics`` prints. The figures come from the running
totals on ``shim_rank_fallback`` and ``rank_report_failure`` records, which
``each`` mode writes, and on ``gauges`` records, which carry them in ``summary``
mode. A total counts from its supervisor's start, not from the start of the
window, and across restarts it is a lower bound. Records carry no process
identity, on purpose, so a restart shows only as a total that falls. ``each``
mode records a total at every occurrence and ``summary`` mode only on
``gauges``, so one mode can show a fall the other misses: across a restart the
two can report different figures.

Running totals are read in timestamp order. A record with no usable timestamp
has no place in that order, so it is left out: put anywhere else, it could make
a total seem to fall and an earlier count be added twice.
"""

import operator
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.metrics_records import Record

_TOTALS = ("shim_rank_fallbacks", "rank_report_failures")


def ranking_section(records: cabc.Sequence[Record]) -> dict[str, object]:
    """Read the running totals from single records and ``gauges`` alike.

    Each total counts from its supervisor's start, so it may include
    observations older than the window. A total that falls means a new
    supervisor started, and its count is added to the earlier one. A restart
    whose new count has already passed the old one cannot be seen, so treat
    the figure as a lower bound across restarts. A record without a timestamp
    is left out.

    Parameters
    ----------
    records : Sequence[Record]
        Trusted supervisor records for the window.

    Returns
    -------
    dict[str, object]
        A ``ranking`` section, or an empty mapping when nothing was counted.
    """
    timed = [(r.timestamp, r) for r in records if r.timestamp is not None]
    ordered = [record for _, record in sorted(timed, key=operator.itemgetter(0))]
    totals = {
        name: _total([int(r.fields[name]) for r in ordered if name in r.fields])
        for name in _TOTALS
    }
    counted = {name: total for name, total in totals.items() if total}
    return {"ranking": counted} if counted else {}


def _total(running: cabc.Sequence[int]) -> int:
    """Add up running totals, starting afresh wherever one falls.

    Returns
    -------
    int
        The observations the totals stand for.
    """
    earlier = last = 0
    for value in running:
        if value < last:
            earlier += last
        last = value
    return earlier + last
