"""Failed-reply cleanup at the requester and admission ownership boundary.

Only supervisor request cleanup uses this helper. The pure cancellation helper
is shared with ordinary disconnects. Cascading reply failures are cleaned before
pool delivery can launch another child, with one position update per batch.
"""

import typing as typ

from buildlimits.admission_cancellation import cancel_many

if typ.TYPE_CHECKING:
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
