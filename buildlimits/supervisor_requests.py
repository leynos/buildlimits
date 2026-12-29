"""Cancel and retire one failed requester cohort before returning its effects.

One batch updates queue positions once while retaining running group ownership.
"""

import typing as typ

from buildlimits.admission_cancellation import cancel_many

if typ.TYPE_CHECKING:
    from buildlimits import admission, effects, requesters


def cancel_and_retire_failed(
    requests: requesters.Requests, state: admission.Admission
) -> list[effects.Effect]:
    """Cancel one batch of failed connections with a single queue update.

    Returns
    -------
    list[effects.Effect]
        Effects for the supervisor to apply after this batch has been retired. Any
        failures caused by publishing new positions belong to the next batch.

    Examples
    --------
    ``cancel_and_retire_failed(requests, state)`` returns an empty list when idle.
    """
    failed = requests.failed_replies.copy()
    effects = cancel_many(state, failed.intersection(requests.pending))
    retire_failed(requests, failed)
    return effects


def retire_failed(requests: requesters.Requests, failed: set[int]) -> None:
    """Close failed ungrouped requesters and acknowledge the processed batch.

    Call after admission cancellation and before applying returned effects, so
    newly published positions cannot target an already disconnected requester.
    """
    for request in failed.intersection(requests.pending):
        entry = requests.pending.get(request)
        if entry is not None and entry.group_id is None:
            requests.cancel_queued(request)
    requests.failed_replies.difference_update(failed)
