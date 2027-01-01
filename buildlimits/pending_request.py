"""Adapter-side requester state; resource ownership remains with Requests.

This adapter-side record intentionally carries the wire DTO and connection
socket. Domain admission uses its request identifier and value projections.
The record carries the existing request and launch metadata across admission
effects. It introduces no independent cleanup or token-accounting authority.
"""

import dataclasses as dc
import typing as typ

from buildlimits import lease_custody
from buildlimits.priority_class import PriorityClass, classify

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt
    import socket

    from buildlimits import attributes, protocol


@dc.dataclass(slots=True)
class Pending:
    """A request the supervisor has accepted, from arrival to result.

    Attributes
    ----------
    request_id : int
        The admission identifier.
    conn : socket.socket | None
        The requester's connection, until it closes.
    request : protocol.CompileRequest
        What to run.
    fds : list[int]
        The requester's compiler-target descriptors, until the launch child
        has them.
    control_fd : int | None
        The strict lease custody channel, retained separately from compiler
        targets until placement has accepted custody.
    plan : attributes.AttributePlan
        The attributes the compiler will receive.
    arrived : float
        When the request arrived, on the monotonic clock.
    group_id : str | None
        The group serving the request, once admitted.
    admitted : float | None
        When it was admitted, on the monotonic clock.
    admitted_at : datetime | None
        The same admission moment on the UTC wall clock, captured where
        admission is decided so an outcome row can name a trustworthy time.
    exec_error : str | None
        Why the compiler could not start, if it could not.
    cancellation : str
        The bounded first cancellation cause, or ``none``.
    cache_path : str
        The composition selected at successful admission.
    is_request_labelled : bool
        Whether the launch was composed through a shim, so its outcome is
        labelled from the request's own evidence rather than a counter window.
    priority_class : PriorityClass
        Whether the compile gates later ones, derived once from the request's
        own argument vector when it is recorded (ADR 017).
    """

    request_id: int
    conn: socket.socket | None
    request: protocol.CompileRequest
    fds: list[int]
    plan: attributes.AttributePlan
    arrived: float
    control_fd: int | None = None
    group_id: str | None = None
    admitted: float | None = None
    exec_error: str | None = None
    cancellation: str = "none"
    cache_path: str = "direct"
    admitted_at: dt.datetime | None = None
    is_request_labelled: bool = False
    priority_class: PriorityClass = dc.field(init=False)

    def __post_init__(self) -> None:
        """Classify the request once; classification only ever reads it."""
        self.priority_class = classify(
            self.request.argv, self.request.env, self.request.cwd
        )

    @property
    def is_gating(self) -> bool:
        """Whether the request is a gating compile."""
        return self.priority_class is PriorityClass.GATING

    @property
    def retained(self) -> int:
        """Count the request connection and the rights still held."""
        rights = lease_custody.descriptor_count(
            len(self.fds), strict=self.control_fd is not None
        )
        return rights + (self.conn is not None)

    def take_rights(self) -> list[int]:
        """Hand every held right, compiler targets and custody, to the caller.

        Returns
        -------
        list[int]
            For example, a strict request yields its ``control_fd`` once.
        """
        rights, self.fds = self.fds, []
        if self.control_fd is not None:
            rights.append(self.control_fd)
            self.control_fd = None
        return rights

    def stamp_placement(
        self,
        group_id: str,
        clock: cabc.Callable[[], float],
        wall_clock: cabc.Callable[[], dt.datetime],
    ) -> None:
        """Record group identity and fill only missing admission timestamps."""
        self.group_id = group_id
        # Admission normally stamps these before placement. A direct caller may not,
        # so complete the record before the child is forked and never restamp it.
        if self.admitted is None:
            self.admitted = clock()
        if self.admitted_at is None:
            self.admitted_at = wall_clock()
