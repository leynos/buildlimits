"""Cancel failed requester connections before applying their returned effects.

One batch updates queue positions once while retaining running group ownership.
"""

import typing as typ

from buildlimits import stop_report_publication
from buildlimits.admission_cancellation import cancel_many
from buildlimits.replies import Queued, queued_reply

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
    notify: cabc.Callable[[int, Queued], None],
    queue: cabc.Iterable[int],
    stage: stop_watch.StopStage,
) -> tuple[type[Exception], ...]:
    """Attempt every waiter, e.g. one failed send still permits the next.

    Returns
    -------
    tuple[type[Exception], ...]
        Failure classes in occurrence order, including a failed queue traversal.
    """
    failures: list[type[Exception]] = []
    traversal = stop_report_publication.FailureBoundary()
    with traversal:
        for position, request_id in enumerate(queue):
            boundary = stop_report_publication.FailureBoundary()
            with boundary:
                notify(request_id, queued_reply(position, stage))
            if boundary.error_type is not None:
                failures.append(boundary.error_type)
    if traversal.error_type is not None:
        failures.append(traversal.error_type)
    return tuple(failures)
