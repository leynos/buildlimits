"""Notice that a requester has hung up while its request is still held."""

import typing as typ

from buildlimits.request_connections import drop_recorded

if typ.TYPE_CHECKING:
    import selectors

    from buildlimits.pending_request import Pending


def drop_if_gone(
    selector: selectors.BaseSelector, entry: Pending | None
) -> Pending | None:
    """Drop a readable connection whose requester has gone away.

    Parameters
    ----------
    selector : selectors.BaseSelector
        The selector watching the connection.
    entry : Pending | None
        The request whose connection became readable, if still known.

    Returns
    -------
    Pending | None
        The disconnected request, or ``None`` while connected.
    """
    if entry is None or entry.conn is None:
        return None
    try:
        data = entry.conn.recv(1)
    except BlockingIOError:
        return None
    except OSError:
        data = b""
    if data:
        # The protocol has nothing more for the client to send.
        return None
    entry.cancellation = "disconnect"
    drop_recorded(selector, entry)
    return entry
