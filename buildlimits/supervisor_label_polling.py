"""Deliver refusal observations and channel faults at supervisor boundaries.

supervisor_polling calls poll_labels once per periodic tick. supervisor_shutdown
calls drain_labels before its final gauges and terminal record. The latter uses
at most two POLL_BYTES reads within the existing REPORT_BYTES lifetime budget.
It does not wait for future writers or admit work.

rank_report_channel owns those bounds and the consuming file reads. The
request_labels.LabelSource protocol delivers observations and faults through
its reporter. This adapter keeps that delivery at the supervisor boundary,
independent of group removal, cancellation and marker collection.
"""

import typing as typ

from buildlimits.rank_report_channel import POLL_BYTES, REPORT_BYTES

if typ.TYPE_CHECKING:
    from buildlimits.request_labels import LabelSource


def poll_labels(labels: LabelSource) -> None:
    """Report observations and delegate any channel fault to the warning owner.

    Parameters
    ----------
    labels : LabelSource
        The source whose refusals and channel faults are delivered.
    """
    failure = labels.report_refusals()
    if failure is not None:
        labels.report_failure(failure)


def drain_labels(labels: LabelSource) -> None:
    """Consume at most the report's remaining lifetime budget at shutdown.

    Two bounded reads cover the entire report even if the last periodic poll
    never ran. The overflow flag is consumed only once by the channel. This
    command neither admits work nor waits for writers beyond that budget.

    Parameters
    ----------
    labels : LabelSource
        The source to drain before the terminal record.
    """
    for _ in range((REPORT_BYTES + POLL_BYTES - 1) // POLL_BYTES):
        poll_labels(labels)
