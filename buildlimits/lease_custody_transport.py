"""Send the strict custody request and placed scope to the producer.

Transfer the scope's cgroup.events descriptor over the control socket and
require the exact ``armed`` reply before release. Keep descriptor transfer and
the ``CustodyRefusal`` vocabulary here so buildlimits.lease_custody can apply
request policy without parsing replies. The buildlimits.groups module selects
``arm_custody`` by default. The buildlimits.group_placement module
uses the bounded refusal to abandon a held child and report the failure.
"""

import enum
import os
import socket
import stat
import typing as typ

if typ.TYPE_CHECKING:
    from pathlib import Path


class CustodyRefusal(enum.StrEnum):
    """Bounded reasons why a producer did not accept strict custody."""

    REFUSED = "lease_custody_refused"
    TIMED_OUT = "lease_custody_timeout"
    UNAVAILABLE = "lease_custody_unavailable"

    @property
    def message(self) -> str:
        """Fixed operator diagnostic associated with this refusal."""
        return {
            CustodyRefusal.REFUSED: "lease custody refused",
            CustodyRefusal.TIMED_OUT: "lease custody timed out",
            CustodyRefusal.UNAVAILABLE: "lease custodian unavailable",
        }[self]


def arm_custody(
    scope: Path, control: int, *, ack_seconds: float = 5.0
) -> CustodyRefusal | None:
    """Ask the producer to fence the placed scope before its child is released.

    For example, a missing exact ``armed`` acknowledgement returns a bounded
    refusal and leaves the caller responsible for abandoning the held child.

    Returns
    -------
    CustodyRefusal | None
        A bounded refusal reason, or ``None`` after an exact arm acknowledgement.

    Notes
    -----
    Socket and scope-file failures return ``UNAVAILABLE``. No operating-system
    error escapes this boundary.
    """
    try:
        if not stat.S_ISSOCK(os.fstat(control).st_mode):
            return CustodyRefusal.REFUSED
        with socket.socket(fileno=os.dup(control)) as channel:
            if (
                channel.family != socket.AF_UNIX
                or channel.type != socket.SOCK_SEQPACKET
            ):
                return CustodyRefusal.REFUSED
            channel.settimeout(ack_seconds)
            if _arm_scope(channel, scope):
                return None
    except TimeoutError:
        return CustodyRefusal.TIMED_OUT
    except OSError:
        return CustodyRefusal.UNAVAILABLE
    return CustodyRefusal.REFUSED


def _arm_scope(channel: socket.socket, scope: Path) -> bool:
    """Send the opened scope identity and report an exact arm acknowledgement.

    Returns
    -------
    bool
        Whether the producer returned the exact arm acknowledgement.

    Raises
    ------
    OSError
        The scope handle could not be opened or the control exchange failed.
    """  # ruff: ignore[extraneous-docstring-exception] - scope-file and socket operations propagate OSError.
    with (scope / "cgroup.events").open("rb") as events:
        socket.send_fds(channel, [b"arm"], [events.fileno()])
        return channel.recv(6) == b"armed"
