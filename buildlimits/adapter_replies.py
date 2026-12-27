"""Waiting for the supervisor's next reply, with heartbeats between replies.

Only the compiler adapter uses this boundary. It reads one framed reply, writes a
heartbeat line when the interval passes first, and reports a supervisor that
closes or resets the connection as :class:`SupervisorClosedError`, which the
caller reads as a restart or as a lost compiler according to what it was told
before.
"""

import os
import select
import typing as typ

from buildlimits.adapter_connection import AdapterError, SupervisorClosedError
from buildlimits.adapter_invocation import (
    AdmissionAttempt,
    BusyError,
    Progress,
    RestartingError,
    refusal,
)
from buildlimits.framing import TruncatedFrameError
from buildlimits.heartbeat import Heartbeat, write_line
from buildlimits.heartbeat import write_line as stderr
from buildlimits.protocol import (
    Admitted,
    Finished,
    Queued,
    Refused,
    decode_reply,
    recv_frame,
)

if typ.TYPE_CHECKING:
    import socket

    from buildlimits.protocol import Exit, Reply


def next_reply(
    conn: socket.socket, heartbeat: Heartbeat, *, deadline: float | None = None
) -> Reply | None:
    """Wait for one reply, writing a heartbeat line if one falls due.

    Returns
    -------
    Reply | None
        The reply, or ``None`` when the heartbeat interval passed first.

    Raises
    ------
    AdapterError
        If the supervisor closes the connection.
    """
    timeout = heartbeat.timeout()
    if deadline is not None:
        remaining = deadline - heartbeat.clock()
        if remaining <= 0:
            msg = (
                "compile admission did not acknowledge the request before its deadline"
            )
            raise AdapterError(msg)
        timeout = min(timeout, remaining)
    ready, _writable, _errored = select.select([conn], [], [], timeout)
    if not ready:
        write_line(heartbeat.tick())
        return None
    return receive_reply(conn, heartbeat, deadline)


def receive_reply(
    conn: socket.socket, heartbeat: Heartbeat, deadline: float | None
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
            remaining = deadline - heartbeat.clock()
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


def await_result(
    conn: socket.socket,
    heartbeat: Heartbeat,
    attempt: AdmissionAttempt,
    *,
    deadline: float | None = None,
) -> Exit:
    """Relay progress until the supervisor reports the compiler result.

    Returns
    -------
    Exit
        The compiler's exit status reported by the supervisor.

    Raises
    ------
    AdapterError
        If the supervisor refuses the request or replies out of turn.
    BusyError
        If descriptor pressure refuses a request before it is recorded.
    RestartingError
        If the supervisor restarts before the compiler was admitted.
    """  # ruff: ignore[extraneous-docstring-exception] - raised via refusal.
    summary = attempt.summary
    progress = Progress()
    while True:
        reply = _reply_or_restart(conn, heartbeat, deadline, progress)
        match reply:
            case None:
                continue
            case Queued(position=position):
                deadline = None
                progress.recorded = True
                heartbeat.ahead = position
            case Admitted(notice=notice):
                deadline = None
                progress.recorded = progress.admitted = True
                attempt.admitted()
                heartbeat.admitted()
                summary.admission(heartbeat.phase_started)
                stderr(
                    f"[build-limits] {heartbeat.label}: {notice}" if notice else None
                )
            case Finished(exit=exit_):
                summary.outcome = "completed"
                return exit_
            case Refused():
                error = refusal(reply, progress)
                if not isinstance(error, (BusyError, RestartingError)):
                    summary.outcome = "refused"
                raise error
            case other:
                msg = f"unexpected reply {other!r}"
                raise AdapterError(msg)


def _reply_or_restart(
    conn: socket.socket,
    heartbeat: Heartbeat,
    deadline: float | None,
    progress: Progress,
) -> Reply | None:
    """Treat connection loss as a retryable restart only before admission.

    Before admission nothing ran, so the request is safe to resubmit; after it
    the compiler may have, and the build must fail.

    Returns
    -------
    Reply | None
        The decoded reply, or ``None`` after a heartbeat interval.

    Raises
    ------
    SupervisorClosedError
        If the connection closes after admission.
    """
    try:
        if deadline is None:
            return next_reply(conn, heartbeat)
        return next_reply(conn, heartbeat, deadline=deadline)
    except SupervisorClosedError as error:
        if progress.admitted:
            raise
        raise progress.restart(str(error)) from error
