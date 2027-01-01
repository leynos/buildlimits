"""Rank cache-miss compiles and observe the refusals their shims report (ADR 016).

:class:`Ranking` composes the report channel, the parser and the reporter.
:mod:`buildlimits.request_labels` asks it to prepare each wrapped request and
to report refusals at the supervisor's polls.
"""

import dataclasses as dc
import typing as typ

from buildlimits.compiler_shim import OOM_REPORT_VARIABLE, OOM_VARIABLE
from buildlimits.rank_refusal_parser import parse_refusals
from buildlimits.rank_refusal_reporter import RefusalReporter
from buildlimits.rank_report_channel import (
    RankReportChannel,
    ReportFailure,
    error_category,
)

if typ.TYPE_CHECKING:
    from pathlib import Path


@dc.dataclass(frozen=True, slots=True)
class RefusalBatch:
    """Observed reasons and a channel fault before counting or delivery.

    Attributes
    ----------
    reasons : tuple[str, ...]
        One closed reason for each observed refusal.
    failure : ReportFailure | None
        The channel fault met while reading, if any.
    """

    reasons: tuple[str, ...]
    failure: ReportFailure | None


class Ranking:
    """Compose independent report, parsing and delivery capabilities.

    For example, prepare_request(env) advertises bounded channels lazily and
    report_refusals() observes them on a supervisor poll.
    """

    def __init__(
        self,
        score: int,
        report: Path,
        reporter: RefusalReporter | None = None,
    ) -> None:
        """Bind the score, channels and optional counter without I/O.

        Parameters
        ----------
        score : int
            The ``oom_score_adj`` each wrapped compile is raised to.
        report : Path
            Where shims append refusals.
        reporter : RefusalReporter | None
            Counts and warns; by default refusals are read and warnings are
            discarded.
        """
        self.score = score
        self.report = report
        self.channel = RankReportChannel(report)
        self._pending = b""
        self.reporter = reporter or RefusalReporter(score, None, _ignore_warning)

    @property
    def reserve(self) -> Path:
        """The preallocated overflow flag path."""
        return self.channel.reserve

    def prepare_request(self, env: dict[str, str]) -> None:
        """Prepare channels and inject the supervisor's ranking settings.

        Parameters
        ----------
        env : dict[str, str]
            The request's environment, which gains the score and the report
            path (empty when the report cannot be prepared).
        """
        if not self.channel.ready:
            try:
                self.channel.prepare()
            except OSError as error:
                self.reporter.preparation_failed(error_category(error))
        env[OOM_VARIABLE] = str(self.score)
        env[OOM_REPORT_VARIABLE] = str(self.report) if self.channel.ready else ""

    def take_report(self) -> RefusalBatch:
        """Consume new evidence without changing the counter or journal.

        Returns
        -------
        RefusalBatch
            Decoded observations ready for explicit delivery.
        """
        reading = self.channel.take_new()
        self._pending, reasons = parse_refusals(self._pending, reading.data)
        if reading.overflow:
            reasons = (*reasons, "other")
        return RefusalBatch(reasons, reading.failure)

    def report_refusals(self) -> ReportFailure | None:
        """Consume and report observations, returning any channel fault.

        Returns
        -------
        ReportFailure | None
            A channel failure for the supervisor boundary.
        """
        batch = self.take_report()
        for reason in batch.reasons:
            self.reporter.observe(reason)
        return batch.failure


def _ignore_warning(_message: str) -> None:
    """Leave warning delivery inert unless composition supplies a sink."""
