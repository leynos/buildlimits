"""Waiting for the supervisor's next reply, with heartbeats between replies.

Only the compiler adapter uses this boundary. It decodes one framed reply
without producing diagnostics. It reports a supervisor that closes or resets
the connection as :class:`SupervisorClosedError`, which the
caller reads as a restart or as a lost compiler according to what it was told
before.
"""

import os
import select
import typing as typ

from buildlimits.adapter_connection import (
    AdapterError,
    ReplyTiming,
    SupervisorClosedError,
)
from buildlimits.framing import TruncatedFrameError
from buildlimits.protocol import decode_reply, recv_frame

if typ.TYPE_CHECKING:
    import socket

    from buildlimits.adapter_reply_reader import ReplyReader
    from buildlimits.protocol import Reply


def next_reply(
    conn: socket.socket,
    timing: ReplyTiming,
    *,
    deadline: float | None = None,
    reader: ReplyReader | None = None,
) -> Reply | None:
    """Read a reply when ready, bounded by the next pulse deadline.

    Supply the connection's reader to retain partial bytes across observation
    deadlines. The admission loop always supplies it. Without a reader, the
    established blocking complete-frame convenience path remains available.

    Returns
    -------
    Reply | None
        The reply, or ``None`` when the heartbeat interval passed first.

    Raises
    ------
    AdapterError
        If the supervisor closes the connection.
    """
    if reader is not None:
        body = reader.read(conn, timing, deadline)
        return None if body is None else decode_reply(body)
    timeout = timing.timeout()
    if deadline is not None:
        remaining = deadline - timing.clock()
        if remaining <= 0:
            msg = (
                "compile admission did not acknowledge the request before its deadline"
            )
            raise AdapterError(msg)
        timeout = min(timeout, remaining)
    ready, _writable, _errored = select.select([conn], [], [], timeout)
    if not ready:
        return None
    return receive_reply(conn, timing, deadline)


def receive_reply(
    conn: socket.socket, timing: ReplyTiming, deadline: float | None
) -> Reply:
    """Decode a ready reply, reclaim stray fds and always restore its timeout.

    Returns
    -------
    Reply
        Decoded reply after reclaiming unsolicited descriptors.

    Raises
    ------
    AdapterError
        If the reply deadline expires.
    SupervisorClosedError
        If the supervisor closes or resets the connection.
    """
    original = conn.gettimeout()
    try:
        if deadline is not None:
            remaining = deadline - timing.clock()
            if remaining <= 0:
                msg = "compile admission reply deadline expired"
                raise AdapterError(msg)
            conn.settimeout(remaining)
        frame = recv_frame(conn)
    except ConnectionError, TruncatedFrameError:
        frame = None
    finally:
        conn.settimeout(original)
    if frame is None:
        msg = "the build-limits supervisor closed the connection"
        raise SupervisorClosedError(msg)
    body, stray = frame
    for fd in stray:
        os.close(fd)
    return decode_reply(body)
