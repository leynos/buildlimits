"""Retain one adapter reply across observation deadlines.

Only the admission reply loop owns this reader. Generic blocking framing stays
unchanged. Length validation and ancillary receipt reuse the framing codec and
receiver. Replies never own compiler descriptors, so received rights are closed
immediately even while a partial header or body waits for its next bytes.
"""

import contextlib
import select
import typing as typ

from buildlimits.adapter_connection import AdapterError, SupervisorClosedError
from buildlimits.descriptors import close_all
from buildlimits.frame_payload import FRAME_HEADER_BYTES, frame_length
from buildlimits.framing import MAX_FDS, DescriptorTruncationError, receive_chunk

if typ.TYPE_CHECKING:
    import socket

    from buildlimits.adapter_connection import ReplyTiming


class ReplyReader:
    """Accumulate one bounded frame while allowing observation-time yields.

    For example, read(conn, timing, deadline=None) returns None at the next
    observation deadline, retaining bytes until a later call completes them.
    """

    def __init__(self) -> None:
        """Begin at a fresh frame header with no owned descriptors."""
        self._data = bytearray()
        self._reset()

    def _reset(self) -> None:
        """Start the next frame after a complete body."""
        self._data.clear()
        self._target = FRAME_HEADER_BYTES
        self._body = False

    def read(
        self, conn: socket.socket, timing: ReplyTiming, deadline: float | None
    ) -> bytes | None:
        """Read a body or yield with partial state at an observation deadline.

        Returns
        -------
        bytes | None
            One complete body, or an observation deadline with retained data.

        Admission deadline and ancillary truncation errors propagate from
        the bounded receive operation.

        Raises
        ------
        SupervisorClosedError
            If the stream closes or resets during a reply.
        """
        original = conn.gettimeout()
        until = timing.clock() + max(0.0, timing.timeout())
        try:
            return self._read_until(conn, timing, until, deadline)
        except ConnectionError as error:
            msg = "the build-limits supervisor closed the connection"
            raise SupervisorClosedError(msg) from error
        finally:
            with contextlib.suppress(OSError):
                conn.settimeout(original)

    def _read_until(
        self,
        conn: socket.socket,
        timing: ReplyTiming,
        until: float,
        deadline: float | None,
    ) -> bytes | None:
        """Accumulate chunks while selecting until the current observation limit.

        Returns
        -------
        bytes | None
            A completed body or a bounded observation yield.

        """
        while True:
            remaining = self._remaining(timing, until, deadline)
            ready, _, _ = select.select([conn], [], [], max(0.0, remaining))
            if not ready:
                self._remaining(timing, until, deadline)
                return None
            conn.settimeout(max(0.001, self._remaining(timing, until, deadline)))
            try:
                data = self._receive(conn)
            except TimeoutError:
                self._remaining(timing, until, deadline)
                return None
            body = self._consume(data)
            if body is not None:
                return body
            if remaining <= 0:
                return None

    def _receive(self, conn: socket.socket) -> bytes:
        """Receive one owned chunk and close unsolicited descriptors immediately.

        Returns
        -------
        bytes
            Nonempty bytes within the current frame boundary.

        Raises
        ------
        DescriptorTruncationError
            If ancillary receipt was truncated.
        SupervisorClosedError
            If the stream ends before a reply completes.
        """
        data, rights, truncated = receive_chunk(
            conn, self._target - len(self._data), MAX_FDS
        )
        close_all(rights)
        if truncated:
            raise DescriptorTruncationError
        if not data:
            msg = "the build-limits supervisor closed the connection"
            raise SupervisorClosedError(msg)
        return data

    def _consume(self, data: bytes) -> bytes | None:
        """Advance the frame boundary after one nonempty received chunk.

        Returns
        -------
        bytes | None
            Completed body or an incomplete header/body. The shared framing
            validator rejects excessive declared lengths before body receipt.
        """
        self._data.extend(data)
        if len(self._data) != self._target:
            return None
        if self._body:
            body = bytes(self._data)
            self._reset()
            return body
        self._target = frame_length(bytes(self._data))
        self._data.clear()
        self._body = True
        if self._target == 0:
            self._reset()
            return b""
        return None

    @staticmethod
    def _remaining(timing: ReplyTiming, until: float, deadline: float | None) -> float:
        """Apply the admission deadline without extending the observation wait.

        Returns
        -------
        float
            Remaining bounded wait.

        Raises
        ------
        AdapterError
            If admission processing has reached its original deadline.
        """
        now = timing.clock()
        if deadline is not None and deadline <= now:
            msg = "compile admission reply deadline expired"
            raise AdapterError(msg)
        return until - now if deadline is None else min(until, deadline) - now
