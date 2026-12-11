"""Accept one connection and feed its request to admission.

The listener's error policy sits beside the submission it feeds: a temporary
condition is ignored, descriptor exhaustion pauses accepting, and anything else
is a real fault. :class:`buildlimits.supervisor.Supervisor` binds this function
as its ``_accept`` method.
"""

import errno
import typing as typ

if typ.TYPE_CHECKING:
    from buildlimits.supervisor import Supervisor


def accept(supervisor: Supervisor) -> None:
    """Accept one connection and queue its compile request.

    Parameters
    ----------
    supervisor : Supervisor
        The owner of the listener, the requests, admission and pressure.

    Raises
    ------
    OSError
        If acceptance fails for a reason other than temporary pressure.
    """
    if supervisor.listener is None:
        return
    try:
        entry = supervisor.requests.accept(supervisor.listener, supervisor.status)
    except OSError as error:
        if error.errno in {errno.EAGAIN, errno.EWOULDBLOCK}:
            return
        if error.errno not in {errno.EMFILE, errno.ENFILE}:
            raise
        supervisor.pressure.pause(
            supervisor.listener,
            error.errno,
            supervisor.requests.descriptors,
            supervisor.requests.retained,
        )
        return
    if entry is not None:
        effects = supervisor.admission.submit(
            entry.request_id,
            cacheable=entry.request.cacheable,
            preferred=entry.is_gating,
        )
        supervisor._apply(effects)
