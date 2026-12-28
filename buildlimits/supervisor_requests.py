"""Cancel failed requester connections before applying their returned effects.

One batch updates queue positions once while retaining running group ownership.
"""

import typing as typ

from buildlimits.admission_cancellation import cancel_many

if typ.TYPE_CHECKING:
    from buildlimits import admission, effects, requesters


def cancel_failed(
    requests: requesters.Requests, state: admission.Admission
) -> list[effects.Effect]:
    """Cancel one batch of failed connections with a single queue update.

    Returns
    -------
    list[effects.Effect]
        Effects for the supervisor to apply after retiring this batch. Any
        failures caused by publishing new positions belong to the next batch.

    Examples
    --------
    ``cancel_failed(requests, state)`` returns an empty list when idle.
    """
    failed = set(requests.failed_replies)
    retained = failed.intersection(requests.pending)
    pending_effects = cancel_many(state, retained)
    for request in retained:
        entry = requests.pending.get(request)
        if entry is not None and entry.group_id is None:
            requests.cancel_queued(request)
    requests.failed_replies.difference_update(failed)
    return pending_effects
