"""Route each ranking fallback and report fault to a record or a total.

``supervisor_composition`` builds one emitter for a supervisor from the metrics
port, the admission counts and the ``Summaries``. The ranking code calls it with
an event name and fields. The journal policy decides: ``LabelMetrics`` writes the
event with the gauge snapshot, or ``SummaryTotals`` keeps its running total for
the next ``gauges`` record.
An event whose total is missing or not a whole number is written, not dropped.
"""

import typing as typ

from buildlimits.metrics_gauges import RANK_TOTAL_FIELDS
from buildlimits.summary_totals import RankEvent
from buildlimits.supervisor_label_setup import LabelMetrics

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission import Counts
    from buildlimits.journal_success import Summaries
    from buildlimits.metrics import MetricsPort
    from buildlimits.supervisor_label_setup import RankEmit


def rank_emitter(
    metrics: MetricsPort,
    counts: cabc.Callable[[], Counts],
    summaries: Summaries,
) -> RankEmit:
    """Record or count each ranking fallback and report fault, as policy says.

    Parameters
    ----------
    metrics : MetricsPort
        Where a written event goes.
    counts : Callable[[], Counts]
        The admission books' current counts, read as each event is written.
    summaries : Summaries
        The journal policy, and the totals it counts into.

    Returns
    -------
    RankEmit
        Takes an event name and its fields.
    """
    record = LabelMetrics(metrics, counts).emit
    policy, totals = summaries.policy, summaries.totals

    def emit(event: str, /, **fields: object) -> None:
        """Write the event, or keep only its running total."""
        if not policy.summarizes_rank(event):
            record(event, **fields)
            return
        counted = RankEvent(event)
        total = fields.get(RANK_TOTAL_FIELDS[counted])
        if isinstance(total, int):
            totals.note_rank(counted, total)
        else:
            # Nothing to count, so the record itself keeps the event.
            record(event, **fields)

    return emit
