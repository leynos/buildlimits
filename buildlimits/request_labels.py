"""Compose a cached request with its shim and collect its evidence (ADR 014).

The supervisor owns two small pieces of runtime state under the user's runtime
directory: one shim per concrete compiler and one marker per live group. The
composer (:mod:`buildlimits.request_composer`) installs the first and decides
how a request is wrapped; the collector (:mod:`buildlimits.request_collector`)
reserves, reads and removes the second. :class:`RequestLabels` holds one of
each and offers the groups only the :class:`LabelSource` interface. Every
failure falls back to the counter window for that request with a closed reason;
nothing here can fail a build.
"""

import dataclasses as dc
import types
import typing as typ

from buildlimits.compiler_shim import OOM_REPORT_VARIABLE, OOM_VARIABLE
from buildlimits.rank_refusal_parser import parse_refusals
from buildlimits.rank_refusal_reporter import RefusalReporter
from buildlimits.rank_report_channel import (
    RankReportChannel,
    ReportFailure,
    error_category,
)
from buildlimits.request_collector import MarkerCollector
from buildlimits.request_composer import (
    ComposedLaunch,
    Labelled,
    RankedLaunch,
    RankingComposer,
    ShimComposer,
    Unlabelled,
)
from buildlimits.request_fallbacks import FallbackCounter

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.effects import Exit
    from buildlimits.outcome_request_label import RequestEvidence


@dc.dataclass(frozen=True, slots=True)
class RefusalBatch:
    """Observed reasons and a channel fault before counting or delivery."""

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
        """Bind the score, channels and optional counter without I/O."""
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
        """Prepare channels and inject the supervisor's ranking settings."""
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


def _ignore_failure(_failure: ReportFailure, /) -> None:
    """Ignore an impossible fault from a source without ranking."""


def _ignore_warning(_message: str) -> None:
    """Leave warning delivery inert unless composition supplies a sink."""


@dc.dataclass(frozen=True, slots=True)
class LabelPolicy:
    """Optional ranking and fallback tally shared by one recording source."""

    ranking: Ranking | None = None
    fallbacks: FallbackCounter | None = None


class LabelSource(typ.Protocol):
    """What :class:`~buildlimits.groups.Groups` needs from request labelling."""

    @property
    def fallbacks(self) -> cabc.Mapping[str, int]:
        """Launches left to the counter window, by closed reason (read-only)."""
        ...

    def prepare_and_compose(
        self,
        argv: cabc.Sequence[str],
        env: cabc.Mapping[str, str],
        group_id: str | None,
        cwd: str,
        /,
    ) -> ComposedLaunch:
        """Prepare report files and compose a cached request with its optional marker.

        The result says whether the request is labelled; the caller records
        that on its own state.
        """
        ...

    def start(self) -> None:
        """Create the marker directory and delete markers an earlier run left.

        This touches the file system, so the composition root calls it by name
        before the first request is composed.
        """
        ...

    def take(self, group_id: str, exit_: Exit | None, /) -> RequestEvidence | None:
        """Read one group's evidence and remove its marker, or ``None``.

        The marker is deleted, so the evidence can be taken once.
        """
        ...

    def report_refusals(self) -> ReportFailure | None:
        """Observe late diagnostics from detached compiles."""

    def report_failure(self, failure: ReportFailure, /) -> None:
        """Report a typed fault through this source's warning owner."""

    def discard(self, group_id: str, /) -> None:
        """Forget a group that never ran."""


class NoLabels:
    """The label source for every mode that does not label per request."""

    def __init__(self) -> None:
        """Start with no fallbacks, since nothing is ever composed.

        The one shared instance serves every group, so the empty tally is a
        read-only view that no caller can use to gather state.
        """
        self.fallbacks: cabc.Mapping[str, int] = types.MappingProxyType({})

    def prepare_and_compose(  # ruff: ignore[unused-self]  # protocol member; pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        argv: cabc.Sequence[str],
        env: cabc.Mapping[str, str],
        _group_id: str | None,
        _cwd: str,
        /,
    ) -> ComposedLaunch:
        """Leave the request exactly as the caller sent it, reserving nothing.

        Returns
        -------
        ComposedLaunch
            The unchanged argv and environment, unlabelled.
        """
        return Unlabelled(tuple(argv), dict(env))

    def start(self) -> None:
        """Do nothing: there is no marker directory to prepare."""

    def take(  # ruff: ignore[unused-self] - protocol member.  # pylint: disable=useless-return
        self, _group_id: str, _exit: Exit | None
    ) -> RequestEvidence | None:
        """Report that no group has evidence.

        Returns
        -------
        RequestEvidence | None
            Always ``None``.
        """
        return None

    def report_refusals(self) -> ReportFailure | None:
        """Do nothing because this source has no compiler diagnostics."""

    report_failure = staticmethod(_ignore_failure)

    def discard(self, _group_id: str) -> None:
        """Do nothing: no state was kept for the group."""


NO_LABELS = NoLabels()


class _ShimRequests:
    """Share shim installation and diagnostics across both marker policies."""

    def __init__(
        self,
        composer: ShimComposer | RankingComposer,
        counter: FallbackCounter,
        *,
        ranking: Ranking | None,
    ) -> None:
        """Configure the composer without creating files."""
        self._prepare = ranking.prepare_request if ranking is not None else None
        self.report_refusals = (
            ranking.report_refusals
            if ranking is not None
            else NO_LABELS.report_refusals
        )
        self.report_failure = (
            ranking.reporter.report_failure if ranking is not None else _ignore_failure
        )
        self._reporter = ranking.reporter if ranking is not None else None
        self._counter = counter
        self._composer = composer

    @property
    def fallbacks(self) -> cabc.Mapping[str, int]:
        """Launches left to the counter window, by closed reason (a live view).

        The view follows every later count but cannot be written through.
        """
        return types.MappingProxyType(self._counter.counts)

    def prepare_and_compose(  # pylint: disable=too-many-arguments,too-many-positional-arguments  # the request's own four parts.
        self,
        argv: cabc.Sequence[str],
        env: cabc.Mapping[str, str],
        group_id: str | None,
        cwd: str,
        /,
    ) -> ComposedLaunch:
        """Install the shim, prepare ranking reports and reserve any marker.

        This command can create or replace report files, inject ranking settings
        and deliver a fallback observation. A launch with no group is left as
        sent because it has nowhere to report.

        Returns
        -------
        ComposedLaunch
            The composed launch, with a marker only while recording.
        """
        if group_id is None:
            return Unlabelled(tuple(argv), dict(env))
        launch = self._composer.compose_and_reserve(argv, env, group_id, cwd)
        if self._prepare is None:
            return launch
        match launch:
            case Labelled() | RankedLaunch():
                self._prepare(launch.env)
            case Unlabelled(reason=reason):
                if reason is not None and self._reporter is not None:
                    self._reporter.fallback(reason)
        return launch


class _ShimSource:
    """Bind the concrete shim commands independently of marker collection."""

    prepare_and_compose: cabc.Callable[
        [cabc.Sequence[str], cabc.Mapping[str, str], str | None, str], ComposedLaunch
    ]
    report_refusals: cabc.Callable[[], ReportFailure | None]
    report_failure: cabc.Callable[[ReportFailure], None]
    fallbacks: cabc.Mapping[str, int]

    def __init__(self, requests: _ShimRequests) -> None:
        """Expose the composer's live view and its two commands."""
        self.prepare_and_compose = requests.prepare_and_compose
        self.report_refusals = requests.report_refusals
        self.report_failure = requests.report_failure
        self.fallbacks = requests.fallbacks


class RankingOnly(_ShimSource):
    """Compose a source with ranking commands and the null marker commands."""

    start = staticmethod(NO_LABELS.start)
    discard = staticmethod(NO_LABELS.discard)
    take = staticmethod(NO_LABELS.take)

    def __init__(
        self,
        runtime_dir: Path,
        *,
        ranking: Ranking,
        fallbacks: FallbackCounter | None = None,
    ) -> None:
        """Use only the ranking channel for this supervisor."""
        counter = FallbackCounter() if fallbacks is None else fallbacks
        composer = RankingComposer(runtime_dir / "shims", counter)
        super().__init__(
            _ShimRequests(
                composer,
                counter,
                ranking=ranking,
            )
        )


class RequestLabels(_ShimSource):
    """Compose shims with per-group evidence and optional ranking."""

    start: cabc.Callable[[], None]
    discard: cabc.Callable[[str], None]
    take: cabc.Callable[[str, Exit | None], RequestEvidence | None]

    def __init__(
        self,
        runtime_dir: Path,
        process_id: int,
        *,
        policy: LabelPolicy | None = None,
    ) -> None:
        """Bind marker commands without touching the runtime directory."""
        policy = policy or LabelPolicy()
        collector = MarkerCollector(runtime_dir / "markers", process_id)
        counter = FallbackCounter() if policy.fallbacks is None else policy.fallbacks
        composer = ShimComposer(runtime_dir / "shims", collector, counter)
        super().__init__(
            _ShimRequests(
                composer,
                counter,
                ranking=policy.ranking,
            )
        )
        self.fallback_counter = counter
        self.start = collector.start
        self.discard = collector.discard
        self.take = collector.take
