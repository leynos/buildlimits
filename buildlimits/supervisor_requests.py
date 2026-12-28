"""Stop progress and failed-reply cleanup at the requester boundary.

Ordinary disconnects share the same cancellation helper as failed replies.
Cascading reply failures are cleaned before
pool delivery can launch another child, with one position update per batch.
Unexpected stop-stage send errors are counted after every waiter is attempted.
"""

import typing as typ

from buildlimits import stop_report_publication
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
    *,
    on_failure: cabc.Callable[[type[Exception]], None] | None = None,
) -> int:
    """Send every queued adapter its current position and the stop stage.

    Returns
    -------
    int
        Number of failures handled at this boundary. Without ``on_failure``,
        only ``OSError`` is handled and other exceptions propagate. With the
        callback, every ordinary exception is counted and its type is reported.

    Examples
    --------
    ``notify_waiters(requests, queue, stage, on_failure=record_failure_type)``
    still returns a count while reporting each exception class to the callback.
    """
    failures = 0
    for position, request_id in enumerate(queue):
        reply = Queued(position, stage.value)
        if on_failure is None:
            try:
                requests.notify(request_id, reply)
            except OSError:
                failures += 1
            continue

        boundary = stop_report_publication.FailureBoundary()
        with boundary:
            requests.notify(request_id, reply)
        if boundary.error_type is not None:
            failures += 1
            on_failure(boundary.error_type)
    return failures
