"""Compose the supervisor's label policy, rank routing and admission notice.

:func:`label_setup` projects the supervisor's settings, groups, metrics port and
admission counts into a ``LabelSetup`` for ranking and request labels.
``supervisor`` and ``supervisor_outcome_setup`` call it. The rank events it
routes go to ``LabelMetrics`` as records, or into ``SummaryTotals`` as running
totals, as the journal policy says. :func:`announce_admission` writes the
supervisor's one start-up line naming the token pool and cache mode.
"""

import functools
import typing as typ

from buildlimits.journal_priority import Priority
from buildlimits.supervisor_label_setup import LabelMetrics, LabelSetup

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.config import SupervisorConfig
    from buildlimits.journal import Journal
    from buildlimits.supervisor import Supervisor


def announce_admission(
    settings: SupervisorConfig, journal: cabc.Callable[[str], None]
) -> None:
    """Say what the supervisor is about to admit, and from which pool.

    Parameters
    ----------
    settings : SupervisorConfig
        The validated configuration.
    journal : Callable[[str], None]
        The journal writer.
    """
    backend = settings.pool_backend
    if backend == "guildmaster":
        backend = f"{backend} ({settings.device})"
    journal(
        f"admitting up to {settings.slots} compiler group(s) from "
        f"{backend}; cache mode {settings.cache_mode}"
    )


def label_setup(supervisor: Supervisor, journal: Journal) -> LabelSetup | None:
    """Project only ranking and label resources from the application owner.

    Parameters
    ----------
    supervisor : Supervisor
        The application owner to project from.
    journal : Journal
        Where ranking warnings are written.

    Returns
    -------
    LabelSetup | None
        Explicit composition inputs, or no cached label policy.
    """
    if supervisor.settings.cache_mode != "sccache":
        return None
    return LabelSetup(
        supervisor.settings.socket_path.parent,
        supervisor.settings.compiler_oom_score_adj,
        supervisor.groups.process_id,
        supervisor.groups.oom_ranker,
        _rank_emitter(supervisor),
        functools.partial(journal.write, priority=Priority.WARNING),
    )


def _rank_emitter(supervisor: Supervisor) -> cabc.Callable[..., None]:
    """Record or count each ranking fallback and report fault, as policy says.

    Returns
    -------
    Callable[..., None]
        Takes an event name and its fields.
    """
    record = LabelMetrics(supervisor.metrics, supervisor.admission.counts).emit
    policy, totals = supervisor.summaries.policy, supervisor.summaries.totals

    def emit(event: str, **fields: object) -> None:
        """Write the event, or keep only its running total."""
        if policy.summarizes_rank(event):
            totals.note_rank(event, **fields)
        else:
            record(event, **fields)

    return emit
