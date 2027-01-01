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
    from buildlimits.rank_report_channel import ReportFailure
    from buildlimits.ranking_policy import Ranking


def _ignore_failure(_failure: ReportFailure, /) -> None:
    """Ignore an impossible fault from a source without ranking."""


@dc.dataclass(frozen=True, slots=True)
class LabelPolicy:
    """Optional ranking and fallback tally shared by one recording source.

    Attributes
    ----------
    ranking : Ranking | None
        Ranks wrapped compiles, or None to leave them unranked.
    fallbacks : FallbackCounter | None
        A tally to keep filling, or None for a new one.
    """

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

        Parameters
        ----------
        argv : Sequence[str]
            The compiler invocation.
        env : Mapping[str, str]
            The request's environment.
        group_id : str | None
            The admission group, or None when the launch has none.
        cwd : str
            The request's working directory.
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
        """Report a typed fault through this source's warning owner.

        Parameters
        ----------
        failure : ReportFailure
            The fault that report_refusals() returned.
        """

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

        Parameters
        ----------
        argv : Sequence[str]
            The compiler invocation, returned unchanged.
        env : Mapping[str, str]
            The request's environment, returned as a copy.
        _group_id : str | None
            Unused.
        _cwd : str
            Unused.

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
        """Use only the ranking channel for this supervisor.

        Parameters
        ----------
        runtime_dir : Path
            The supervisor's runtime directory, which holds the shims.
        ranking : Ranking
            Ranks wrapped compiles and reports refusals.
        fallbacks : FallbackCounter | None
            A tally to keep filling, or None for a new one.
        """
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
        """Bind marker commands without touching the runtime directory.

        Parameters
        ----------
        runtime_dir : Path
            The supervisor's runtime directory, for shims and markers.
        process_id : int
            The supervisor's process ID, which the marker collector uses.
        policy : LabelPolicy | None
            Optional ranking and a shared fallback tally.
        """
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
