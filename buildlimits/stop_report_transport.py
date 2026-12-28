"""Send stop-stage queue replies through the injected requester transport.

The report scheduler calls notify_waiters. It attempts every reachable waiter
and returns failure classes for the scheduler to publish through its sinks.
"""

import typing as typ

from buildlimits import stop_report_publication
from buildlimits.replies import queued_reply

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits import replies, stop_watch


def notify_waiters(
    notify: cabc.Callable[[int, replies.Queued], None],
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
