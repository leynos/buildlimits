"""Recognize the journal stream systemd connected to a supervisor's output.

Both the routine-line policy and the fault priorities need to know whether a
stream is systemd's journal stream, because only that stream understands a
leading ``<N>`` syslog priority. The probe lives here so neither of them has to
import the other, and so does :func:`line_prefix`, the one place that turns a
fault priority into that prefix for a stream: the priority table itself stays
pure policy in :mod:`buildlimits.journal_priority`.
"""

import enum
import os
import typing as typ

from buildlimits.journal_priority import Priority

if typ.TYPE_CHECKING:
    import collections.abc as cabc

# systemd names the stream it connected for the unit's standard error here.
JOURNAL_STREAM_VARIABLE = "JOURNAL_STREAM"


class JournalStream(enum.Enum):
    """What the start-up environment says about one supervisor stream.

    Attributes
    ----------
    JOURNAL
        ``JOURNAL_STREAM`` names this stream's device and inode.
    OTHER
        ``JOURNAL_STREAM`` is absent or malformed, or names another stream.
    UNINSPECTABLE
        ``JOURNAL_STREAM`` is well formed, but the stream has no descriptor
        this process can inspect, so the probe cannot tell the two apart.
    """

    JOURNAL = "journal"
    OTHER = "other"
    UNINSPECTABLE = "uninspectable"


def _named_stream(environ: cabc.Mapping[str, str]) -> tuple[int, int] | None:
    """Parse the device and inode systemd recorded, if it recorded both.

    Returns
    -------
    tuple[int, int] | None
        The named device and inode, or ``None`` when the variable is absent or
        does not carry two integers.
    """
    device, _separator, inode = environ.get(JOURNAL_STREAM_VARIABLE, "").partition(":")
    try:
        return int(device), int(inode)
    except ValueError:
        return None


def journal_stream(
    stream: typ.TextIO, environ: cabc.Mapping[str, str]
) -> JournalStream:
    """Classify ``stream`` against the journal stream systemd connected.

    Parameters
    ----------
    stream : IO[str]
        The stream a routine line would be written to.
    environ : Mapping[str, str]
        The environment naming the journal stream, as systemd sets it.

    Returns
    -------
    JournalStream
        ``JOURNAL`` only when ``JOURNAL_STREAM`` names the stream's device and
        inode, so a terminal or a redirected file never sees a priority prefix.
        A stream the probe cannot inspect is reported as ``UNINSPECTABLE``
        rather than folded into ``OTHER``, so the caller decides what an
        unreadable descriptor means instead of the probe guessing.

    Notes
    -----
    ``fileno`` is not total: a stream without a descriptor raises
    ``AttributeError``, an in-memory stream raises ``OSError`` through
    ``io.UnsupportedOperation``, and a closed stream raises ``ValueError``.
    All three are the same fact for this probe, so all three are inspected
    rather than raised.
    """
    named = _named_stream(environ)
    if named is None:
        return JournalStream.OTHER
    try:
        status = os.fstat(stream.fileno())
    except AttributeError, OSError, ValueError:
        return JournalStream.UNINSPECTABLE
    if (status.st_dev, status.st_ino) == named:
        return JournalStream.JOURNAL
    return JournalStream.OTHER


def line_prefix(
    priority: Priority,
    stream: typ.TextIO,
    environ: cabc.Mapping[str, str] | None = None,
) -> str:
    """Prefix a diagnostic line with its priority where the journal reads it.

    Parameters
    ----------
    priority : Priority
        The priority the line is written at.
    stream : IO[str]
        The stream the line is written to.
    environ : Mapping[str, str] | None
        The environment naming systemd's journal stream; ``os.environ`` when
        ``None``.

    Returns
    -------
    str
        ``<N>`` for a non-default priority written to the journal stream, and
        an empty string otherwise, so a terminal or a redirected file never
        shows a literal ``<4>``.

    Examples
    --------
    >>> import io
    >>> line_prefix(Priority.WARNING, io.StringIO(), {})
    ''
    """
    if priority is Priority.INFO:
        return ""
    resolved = os.environ if environ is None else environ
    if journal_stream(stream, resolved) is not JournalStream.JOURNAL:
        return ""
    return f"<{int(priority)}>"
