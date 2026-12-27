"""Stop progress and failed-reply cleanup at the requester boundary.

Ordinary disconnects share the same cancellation helper as failed replies.
Cascading reply failures are cleaned before
pool delivery can launch another child, with one position update per batch.
"""

import contextlib
import typing as typ

from buildlimits.admission_cancellation import cancel_many
from buildlimits.replies import Queued

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.requesters import Requests
    from buildlimits.stop_watch import StopStage
    from buildlimits.supervisor import Supervisor


def cancel_failed(supervisor: Supervisor) -> None:
    """Cancel one batch of failed connections with a single queue update.

    Examples
    --------
    ``cancel_failed(supervisor)`` processes the failures known at entry.
    """
    requests = supervisor.requests
    failed = set(requests.failed_replies)
    retained = failed.intersection(requests.pending)
    supervisor._apply(cancel_many(supervisor.admission, retained))
    for request in retained:
        entry = requests.pending.get(request)
        if entry is not None and entry.group_id is None:
            requests.cancel_queued(request)
    requests.failed_replies.difference_update(failed)


def notify_waiters(
    requests: Requests, queue: cabc.Iterable[int], stage: StopStage
) -> None:
    """Send each queued adapter its current position and the stop stage."""
    for position, request_id in enumerate(queue):
        with contextlib.suppress(OSError):
            requests.notify(request_id, Queued(position, stage.value))
