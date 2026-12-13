"""Compose a cached request with its shim and collect its evidence (ADR 014).

The supervisor owns two small pieces of runtime state under the user's runtime
directory: one shim per concrete compiler and one marker per live group. The
composer (:mod:`buildlimits.request_composer`) installs the first and decides
how a request is wrapped; the collector (:mod:`buildlimits.request_collector`)
allocates, reads and removes the second. :class:`RequestLabels` joins them
behind the :class:`LabelSource` interface the groups use. Every failure falls
back to the counter window for that request with a closed reason; nothing
here can fail a build.
"""

import typing as typ

from buildlimits.request_collector import MarkerCollector
from buildlimits.request_composer import LabelPlan, ShimComposer
from buildlimits.request_fallbacks import FallbackCounter

if typ.TYPE_CHECKING:
    from pathlib import Path

    from buildlimits.effects import Exit
    from buildlimits.outcome_request_label import RequestEvidence
    from buildlimits.pending_request import Pending


class LabelSource(typ.Protocol):
    """What :class:`~buildlimits.groups.Groups` needs from request labelling."""

    @property
    def fallbacks(self) -> dict[str, int]:
        """Launches left to the counter window, by closed reason."""
        ...

    def plan(self, entry: Pending, argv: tuple[str, ...], /) -> LabelPlan:
        """Compose one cached request, recording on ``entry`` whether it is labelled."""
        ...

    def collect(self, group_id: str, exit_: Exit | None, /) -> RequestEvidence | None:
        """Read one group's evidence once, or ``None`` when it has none."""
        ...

    def discard(self, group_id: str, /) -> None:
        """Forget a group that never ran."""


class NoLabels:
    """The label source for every mode that does not label per request."""

    def __init__(self) -> None:
        """Start with no fallbacks, since nothing is ever composed."""
        self.fallbacks: dict[str, int] = {}

    def plan(self, entry: Pending, argv: tuple[str, ...]) -> LabelPlan:  # ruff: ignore[no-self-use] - protocol member.
        """Leave the request exactly as the caller sent it.

        Returns
        -------
        LabelPlan
            The unchanged argv and environment, unlabelled.
        """
        entry.is_request_labelled = False
        return LabelPlan(argv, dict(entry.request.env), is_labelled=False)

    def collect(  # ruff: ignore[no-self-use] - protocol member.  # pylint: disable=useless-return
        self, _group_id: str, _exit: Exit | None
    ) -> RequestEvidence | None:
        """Report that no group has evidence.

        Returns
        -------
        RequestEvidence | None
            Always ``None``.
        """
        return None

    def discard(self, _group_id: str) -> None:
        """Do nothing: no state was kept for the group."""


NO_LABELS = NoLabels()


class RequestLabels(ShimComposer, MarkerCollector):
    """Per-request evidence for cached groups composed through a shim.

    The :class:`LabelSource` the groups use, assembled from the two units that
    do the work: a :class:`~buildlimits.request_composer.ShimComposer` that
    decides how a request is wrapped, and a
    :class:`~buildlimits.request_collector.MarkerCollector` that owns the
    markers. Each keeps its own state and interface; this class adds only the
    wiring between them and :meth:`plan`, so it forwards nothing. They share
    one :class:`~buildlimits.request_fallbacks.FallbackCounter`, which a test or
    a later unit may inject.
    """

    def __init__(
        self, runtime_dir: Path, *, fallbacks: FallbackCounter | None = None
    ) -> None:
        """Name the shim root and marker directory under ``runtime_dir``.

        Construction touches nothing on disk; call :meth:`start` before the
        first request is composed.
        """
        self._counter = FallbackCounter() if fallbacks is None else fallbacks
        MarkerCollector.__init__(self, runtime_dir / "markers")
        ShimComposer.__init__(self, runtime_dir / "shims", self, self._counter)

    @property
    def fallbacks(self) -> dict[str, int]:
        """Launches left to the counter window, by closed reason."""
        return self._counter.counts

    def plan(self, entry: Pending, argv: tuple[str, ...]) -> LabelPlan:
        """Compose one cached request and record the decision on its entry.

        Returns
        -------
        LabelPlan
            The labelled composition, or the request unchanged.
        """
        group_id = entry.group_id
        if group_id is None:
            entry.is_request_labelled = False
            return LabelPlan(argv, dict(entry.request.env), is_labelled=False)
        composed = self.compose(argv, entry.request.env, group_id)
        entry.is_request_labelled = composed.is_labelled
        return composed
