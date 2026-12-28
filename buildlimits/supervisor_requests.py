"""Stop progress and failed-reply cleanup at the requester boundary.

Ordinary disconnects share the same cancellation helper as failed replies.
Cascading reply failures are cleaned before
pool delivery can launch another child, with one position update per batch.
Unexpected stop-stage send errors are counted after every waiter is attempted.
"""

import typing as typ

from buildlimits.admission_cancellation import cancel_many
from buildlimits.replies import Queued

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits import admission, effects, requesters, stop_watch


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


def notify_waiters(
    requests: requesters.Requests,
    queue: cabc.Iterable[int],
    stage: stop_watch.StopStage,
) -> int:
    """Send every queued adapter its current position and the stop stage.

    Returns
    -------
    int
        Number of unexpected ``OSError`` failures that escaped the normal
        failed-reply path. Every waiter is attempted before the count returns.
    """
    failures = 0
    for position, request_id in enumerate(queue):
        try:
            requests.notify(request_id, Queued(position, stage.value))
        except OSError:
            failures += 1
    return failures
