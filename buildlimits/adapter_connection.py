"""Connection ownership and bounded supervisor-availability retries.

Only adapter admission attempts use this boundary. It never executes compilers
or changes admission controls. Queued progress remains in the adapter.
``send_compile_request`` transfers the request and its descriptors.
``BusyError`` identifies descriptor pressure before launch. ``RestartingError``
signals that the supervisor became unavailable before admission.
"""

import contextlib
import dataclasses as dc
import socket
import time
import typing as typ
from pathlib import Path

from buildlimits import attributes, descriptors
from buildlimits.framing import DescriptorSendPressureError
from buildlimits.heartbeat import Heartbeat, write_line
from buildlimits.protocol import CompileRequest, encode_request, send_frame

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.adapter_execution import RequestContext
    from buildlimits.adapter_invocation import Invocation


class AdapterError(Exception):
    """The adapter cannot run the compiler."""


class SupervisorClosedError(AdapterError):
    """The supervisor closed the connection before the exchange finished."""


class BusyError(AdapterError):
    """A request was explicitly refused before launch due to descriptor pressure."""


class RestartingError(AdapterError):
    """The supervisor went away before the compiler was admitted.

    Nothing ran for the request: the supervisor refused it as ``restarting``,
    or its connection ended before any admission reply. It is safe to submit the
    request again, which is what makes a supervisor restart invisible to builds.

    Attributes
    ----------
    recorded : bool
        Whether the supervisor had acknowledged the request as queued. Only then
        did the request wait, and only then is the wait not counted against the
        window in which a supervisor may be unavailable.
    """

    recorded = False

    def __init__(
        self,
        message: str,
        *,
        failure_category: str = "supervisor_unavailable",
        stop_mode: str = "unknown",
    ) -> None:
        """Retain only fixed categories for the retry span."""
        super().__init__(message)
        self.failure_category = failure_category
        self.stop_mode = stop_mode


def unix_socket() -> socket.socket:
    """Create an unconnected Unix stream socket.

    Returns
    -------
    socket.socket
        The socket, owned by the caller.
    """
    return socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)


@dc.dataclass(frozen=True, slots=True)
class Dialler:
    """How the adapter reaches the supervisor.

    Attributes
    ----------
    make_socket : Callable[[], socket.socket]
        Creates each connection attempt's socket.
    sleep : Callable[[float], None]
        Waits between attempts.
    attempted : Callable[[], None] | None
        Counts each physical connection attempt without retaining socket details.
    """

    make_socket: cabc.Callable[[], socket.socket] = unix_socket
    sleep: cabc.Callable[[float], None] = time.sleep
    attempted: cabc.Callable[[], None] | None = None

    def _record_attempt(self) -> None:
        """Notify an optional observer before allocating the attempt's socket."""
        if self.attempted is not None:
            self.attempted()


SYSTEM_DIALLER = Dialler()


def connect(
    path: Path, deadline: float, heartbeat: Heartbeat, dialler: Dialler = SYSTEM_DIALLER
) -> socket.socket:
    """Connect to the supervisor, waiting while it is unavailable.

    Parameters
    ----------
    path : Path
        The supervisor's socket.
    deadline : float
        The monotonic time after which to give up.
    heartbeat : Heartbeat
        Reports the wait and supplies its clock.
    dialler : Dialler
        Creates sockets and waits between attempts.

    Returns
    -------
    socket.socket
        The connection.

    Raises
    ------
    AdapterError
        If the supervisor stays unavailable until the deadline.
    """
    while True:
        dialler._record_attempt()
        conn = None
        try:
            conn = dialler.make_socket()
            conn.settimeout(max(0.001, deadline - heartbeat.clock()))
            conn.connect(str(path))
            conn.settimeout(None)
        except BaseException as error:
            if conn is not None:
                with contextlib.suppress(OSError):
                    conn.close()
            if not isinstance(error, OSError):
                raise
            remaining = deadline - heartbeat.clock()
            if remaining <= 0:
                msg = f"the build-limits supervisor is unavailable at {path}: {error}"
                raise AdapterError(msg) from error
            write_line(heartbeat.tick(waiting_for="the build-limits supervisor"))
            dialler.sleep(min(remaining, 1.0, max(0.05, heartbeat.timeout())))
            continue
        return conn


def send_compile_request(
    conn: socket.socket,
    invocation: Invocation,
    context: RequestContext,
) -> None:
    """Encode and send one admission request within its deadline.

    Parameters
    ----------
    conn : socket.socket
        Connected supervisor channel.
    invocation : Invocation
        Compiler argv, effective environment and cache policy.
    context : RequestContext
        Request heartbeat, attempt deadline and separate custody socket.

    Raises
    ------
    AdapterError
        If the deadline expires before the request is sent.
    BusyError
        If descriptor transfer is refused before any bytes are queued.
    RestartingError
        If the supervisor connection is lost while sending the request.
    """
    fds = descriptors.inheritable_descriptors(exclude={conn.fileno()})
    heartbeat = context.heartbeat
    control = context.custody_control
    request = CompileRequest(
        argv=tuple(invocation.argv),
        cwd=str(Path.cwd()),
        env=dict(invocation.env),
        attributes=attributes.capture(),
        fd_targets=tuple(fds),
        label=heartbeat.label,
        cacheable=invocation.cacheable,
        leased=control is not None,
    )
    if control is not None:
        fds.append(control)
    frame = encode_request(request)
    remaining = context.attempt.deadline - heartbeat.clock()
    if remaining <= 0:
        msg = "compile admission request deadline expired"
        raise AdapterError(msg)
    conn.settimeout(remaining)
    try:
        send_frame(conn, frame, fds)
    except DescriptorSendPressureError as error:
        raise BusyError(str(error)) from error
    except ConnectionError as error:
        msg = f"the build-limits supervisor went away: {error}"
        raise RestartingError(msg) from error
    finally:
        conn.settimeout(None)
