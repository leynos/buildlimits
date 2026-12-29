"""Translate one listener event into admission effects.

The supervisor owns sockets and effect dispatch. Its callbacks let this
adapter handle transient errors and descriptor pressure without depending
on the supervisor's private methods.
"""

import errno
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission import Admission
    from buildlimits.effects import Effect
    from buildlimits.pending_request import Pending
    from buildlimits.supervisor import Supervisor


def accept(
    read: cabc.Callable[[], Pending | None],
    pause_listener: cabc.Callable[[int], None],
    admission: Admission,
) -> list[Effect]:
    """Submit one accepted compile request and return its effects.

    Returns
    -------
    list[Effect]
        Effects in dispatch order, empty when no request was accepted.

    Raises
    ------
    OSError
        If acceptance fails for a reason other than temporary pressure.

    Examples
    --------
    >>> from buildlimits.admission import Admission
    >>> accept(lambda: None, print, Admission())
    []
    """
    try:
        entry = read()
    except OSError as error:
        if error.errno in {errno.EAGAIN, errno.EWOULDBLOCK}:
            return []
        if error.errno not in {errno.EMFILE, errno.ENFILE}:
            raise
        pause_listener(error.errno)
        return []
    if entry is None:
        return []
    return admission.submit(
        entry.request_id,
        cacheable=entry.request.cacheable,
        preferred=entry.is_gating,
    )


def failed_replies(supervisor: Supervisor) -> None:
    """Cancel disconnected requesters before any queued child can launch."""
    while supervisor.requests.failed_replies:
        for request_id in tuple(supervisor.requests.failed_replies):
            supervisor._cancel_pending(request_id)
            supervisor.requests.failed_replies.discard(request_id)


def connection_ready(supervisor: Supervisor, request_id: int) -> None:
    """Cancel a request whose requester has gone away."""
    entry = supervisor.requests.disconnected(request_id)
    if entry is None:
        return
    supervisor._cancel_pending(request_id)
