"""Total the ranking fallbacks and report faults a window saw."""

import math
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.metrics_records import Record

_TOTALS = ("shim_rank_fallbacks", "rank_report_failures")

# The unlabelled ranking launch can fail at the compiler-selection, resolution,
# lookup, or shim-install boundary. Keep this union closed so no path or error
# text can become a journal dimension.
SHIM_RANK_REASONS = frozenset({
    "compiler_unsupported",
    "compiler_lookup_failed",
    "compiler_unresolved",
    "no_compiler",
    "toolchain_argument",
    "proxy_unanswered",
    "proxy_answer_unusable",
    "proxy_check_failed",
    "shim_not_concrete",
    "shim_is_proxy",
    "shim_install_failed",
    "shim_untrusted",
})


def ranking_section(records: cabc.Sequence[Record]) -> dict[str, object]:
    """Read the running totals from single records and ``gauges`` alike.

    Each total counts from its supervisor's start, so it may include
    observations older than the window. A total that falls means a new
    supervisor started, and its count is added to the earlier one. A restart
    whose new count has already passed the old one cannot be seen, so treat
    the figure as a lower bound across restarts.

    Parameters
    ----------
    records : Sequence[Record]
        Trusted supervisor records for the window.

    Returns
    -------
    dict[str, object]
        A ``ranking`` section, or an empty mapping when nothing was counted.
    """
    ordered = sorted(
        records,
        key=lambda record: (
            record.timestamp.timestamp() if record.timestamp is not None else -math.inf
        ),
    )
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
