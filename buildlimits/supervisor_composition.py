"""Compose ranking, request labels and the outcome recorder for one supervisor.

:func:`outcome_wiring` is the composition step ``Supervisor.start`` runs. It
builds the one :class:`~buildlimits.supervisor_label_setup.LabelSetup`, with the
rank emitter from ``supervisor_rank_routing``, and gives the journal's warning
writer to the ranking code and to the recorder. :func:`label_setup` takes only
the settings, groups, emitter and warning sink it projects.
"""

import functools
import typing as typ

from buildlimits.journal_priority import Priority
from buildlimits.supervisor_label_setup import LabelSetup
from buildlimits.supervisor_outcome_setup import build_shell
from buildlimits.supervisor_rank_routing import rank_emitter

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.config import SupervisorConfig
    from buildlimits.groups import Groups
    from buildlimits.journal import Journal
    from buildlimits.supervisor import Supervisor
    from buildlimits.supervisor_label_setup import RankEmit
    from buildlimits.supervisor_outcome_setup import OutcomeWiring


def label_setup(
    settings: SupervisorConfig,
    groups: Groups,
    emit: RankEmit,
    warning_sink: cabc.Callable[[str], None],
) -> LabelSetup | None:
    """Project the inputs of ranking and request labels.

    Parameters
    ----------
    settings : SupervisorConfig
        Supplies the cache mode, runtime directory and compiler score.
    groups : Groups
        Supplies the supervisor's process ID and its ranker.
    emit : RankEmit
        Takes ranking and label events.
    warning_sink : Callable[[str], None]
        Takes ranking warnings.

    Returns
    -------
    LabelSetup | None
        Explicit composition inputs, or no cached label policy.
    """
    if settings.cache_mode != "sccache":
        return None
    return LabelSetup(
        settings.socket_path.parent,
        settings.compiler_oom_score_adj,
        groups.process_id,
        groups.oom_ranker,
        emit,
        warning_sink,
    )


def outcome_wiring(
    supervisor: Supervisor, journal: Journal
) -> tuple[OutcomeWiring, LabelSetup | None]:
    """Build the recorder shell and label source from one journal.

    Parameters
    ----------
    supervisor : Supervisor
        The application owner whose ports are being composed.
    journal : Journal
        Where ranking and recorder warnings are written.

    Returns
    -------
    tuple[OutcomeWiring, LabelSetup | None]
        The shell and its unstarted label source, and the setup that
        ``start_labels`` needs for that source.
    """
    warn = functools.partial(journal.write, priority=Priority.WARNING)
    setup = label_setup(
        supervisor.settings,
        supervisor.groups,
        rank_emitter(
            supervisor.metrics, supervisor.admission.counts, supervisor.summaries
        ),
        warn,
    )
    return build_shell(supervisor, setup, warn), setup
