"""Own bounded report files independently of parsing and diagnostics.

Ranking combines this channel with rank_refusal_parser, then delegates effects
through RefusalReporter. This file layer neither imports nor invokes them.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    from pathlib import Path

REPORT_BYTES = 1024
POLL_BYTES = 512


@dc.dataclass(frozen=True, slots=True)
class ReportFailure:
    """A bounded failure at the primary or reserve read boundary.

    Attributes
    ----------
    operation : Literal['primary', 'reserve', 'prepare']
        The boundary that failed.
    category : Literal['missing', 'denied', 'other']
        The bounded class of the fault.
    """

    operation: typ.Literal["primary", "reserve", "prepare"]
    category: typ.Literal["missing", "denied", "other"] = "other"


@dc.dataclass(frozen=True, slots=True)
class ReportReading:
    """Evidence from surviving channels alongside a recoverable read failure.

    Attributes
    ----------
    data : bytes
        The primary report bytes not seen before.
    overflow : bool
        True once, when the reserve flag was used.
    failure : ReportFailure | None
        The first channel fault, if either read failed.
    """

    data: bytes = b""
    overflow: bool = False
    failure: ReportFailure | None = None


class RankReportChannel:
    """Prepare and read one supervisor's report without logging.

    For example, take_new() retains independent primary and reserve evidence when
    either channel disappears.
    """

    def __init__(self, report: Path) -> None:
        """Bind paths and lifetime accounting without touching files.

        Parameters
        ----------
        report : Path
            The primary report. The reserve flag is its sibling with
            ``.reserve`` appended.
        """
        self.report = report
        self.reserve = report.with_name(report.name + ".reserve")
        self.ready = False
        self._offset = 0
        self._reserve_seen = False

    def prepare(self) -> None:
        """Replace stale primary and overflow channels before advertising them."""
        self.report.unlink(missing_ok=True)
        self.report.touch(exist_ok=False)
        self.reserve.unlink(missing_ok=True)
        with self.reserve.open("xb") as flag:
            flag.write(b"1")
        self.ready = True

    def take_new(self) -> ReportReading:
        """Read both channels, preserving evidence when one channel fails.

        Returns
        -------
        ReportReading
            Up to 512 primary bytes within the 1024-byte lifetime cap, one
            once-only overflow notification, and any bounded read failure.
        """
        if not self.ready:
            return ReportReading()
        data = b""
        failure = None
        try:
            data = self._read_appends()
        except OSError as error:
            failure = ReportFailure("primary", error_category(error))
        overflow = False
        try:
            if not self._reserve_seen and self.reserve.stat().st_size == 0:
                self._reserve_seen = True
                overflow = True
        except OSError as error:
            failure = failure or ReportFailure("reserve", error_category(error))
        return ReportReading(data, overflow, failure)

    def _read_appends(self) -> bytes:
        """Read unseen bytes without exceeding poll or lifetime budgets.

        Returns
        -------
        bytes
            New primary evidence.
        """
        if self._offset >= REPORT_BYTES or self.report.stat().st_size <= self._offset:
            return b""
        with self.report.open("rb", buffering=0) as source:
            source.seek(self._offset)
            data = source.read(min(POLL_BYTES, REPORT_BYTES - self._offset))
        self._offset += len(data)
        return data


def error_category(error: OSError) -> typ.Literal["missing", "denied", "other"]:
    """Classify channel faults without leaking paths or exception text.

    Parameters
    ----------
    error : OSError
        The fault raised by a channel operation.

    Returns
    -------
    Literal["missing", "denied", "other"]
        A bounded diagnostic category.
    """
    match error:
        case FileNotFoundError():
            return "missing"
        case PermissionError():
            return "denied"
        case _:
            return "other"
