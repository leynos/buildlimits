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
