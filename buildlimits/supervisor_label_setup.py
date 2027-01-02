"""Compose request_labels policies and their RefusalReporter from LabelSetup.

supervisor_composition supplies the effect ports at the application root.
"""

import dataclasses as dc
import typing as typ

from buildlimits.metrics import gauge_fields
from buildlimits.rank_refusal_reporter import RefusalReporter
from buildlimits.ranking_policy import Ranking
from buildlimits.request_labels import (
    NO_LABELS,
    LabelPolicy,
    RankingOnly,
    RequestLabels,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.admission_state import Counts
    from buildlimits.metrics import MetricsPort
    from buildlimits.oom_rank import OomRanker
    from buildlimits.request_fallbacks import FallbackCounter
    from buildlimits.request_labels import LabelSource


class RankEmit(typ.Protocol):
    """Take one ranking or label event and its fields."""

    def __call__(self, event: str, /, **fields: object) -> None:
        """Record or count the event."""


@dc.dataclass(frozen=True, slots=True)
class LabelMetrics:
    """Attach fresh admission gauges to label events through the existing port.

    Reuse is scoped to label diagnostics. This adapter does not publish periodic
    gauges, retain snapshots or change admission, and needs no supervisor owner.

    Attributes
    ----------
    port : MetricsPort
        Where events are delivered.
    counts : Callable[[], Counts]
        Reads the current admission counts.
    """

    port: MetricsPort
    counts: cabc.Callable[[], Counts]

    def emit(self, event: str, **fields: object) -> None:
        """Deliver one label observation with its current admission snapshot.

        Parameters
        ----------
        event : str
            The metric event name.
        **fields : object
            The event's own fields.
        """
        self.port.emit(event, **gauge_fields(self.counts()), **fields)


@dc.dataclass(frozen=True, slots=True)
class LabelSetup:
    """Only the resources required by marker and miss-ranking composition.

    Attributes
    ----------
    runtime_dir : Path
        The supervisor's runtime directory.
    score : int
        The configured target; zero disables miss ranking.
    process_id : int
        The supervisor's process ID.
    ranker : OomRanker
        Owns the refusal total.
    emit : RankEmit
        Receives metric events.
    warning_sink : Callable[[str], None]
        Receives operator warnings.
    """

    runtime_dir: Path
    score: int
    process_id: int
    ranker: OomRanker
    emit: RankEmit
    warning_sink: cabc.Callable[[str], None]


def _ranking(setup: LabelSetup) -> Ranking | None:
    """Compose the optional report and its shared diagnostic owner.

    Returns
    -------
    Ranking | None
        A lazy ranking report when the configured score is nonzero.
    """
    if not setup.score:
        return None
    reporter = RefusalReporter(
        setup.score,
        setup.ranker,
        setup.warning_sink,
        setup.emit,
    )
    return Ranking(
        setup.score,
        setup.runtime_dir / "oom-rank.report",
        reporter=reporter,
    )


def ranking_only(
    setup: LabelSetup | None, fallbacks: FallbackCounter | None = None
) -> LabelSource:
    """Keep ranking independent of recording availability.

    Parameters
    ----------
    setup : LabelSetup | None
        Composition inputs, or no cached label policy.
    fallbacks : FallbackCounter | None
        A tally already being reported, which the new source keeps filling.

    Returns
    -------
    LabelSource
        A marker-free source.
    """
    if setup is None:
        return NO_LABELS
    ranking = _ranking(setup)
    if ranking is None:
        return NO_LABELS
    return RankingOnly(setup.runtime_dir, ranking=ranking, fallbacks=fallbacks)


def recording_labels(setup: LabelSetup | None) -> LabelSource:
    """Build the unstarted recording source.

    Parameters
    ----------
    setup : LabelSetup | None
        Composition inputs, or no cached label policy.

    Returns
    -------
    LabelSource
        A marker-owning source for a configured cache.
    """
    if setup is not None:
        return RequestLabels(
            setup.runtime_dir,
            setup.process_id,
            policy=LabelPolicy(ranking=_ranking(setup)),
        )
    return NO_LABELS
