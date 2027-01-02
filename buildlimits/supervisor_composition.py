"""Project the supervisor onto the inputs of label and ranking composition.

:func:`label_setup` picks out the settings, groups and journal that ranking and
request labels need, and gives them the rank emitter built by
``supervisor_rank_routing``. ``supervisor`` and ``supervisor_outcome_setup``
call it.
"""

import functools
import typing as typ

from buildlimits.journal_priority import Priority
from buildlimits.supervisor_label_setup import LabelSetup
from buildlimits.supervisor_rank_routing import rank_emitter

if typ.TYPE_CHECKING:
    from buildlimits.journal import Journal
    from buildlimits.supervisor import Supervisor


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
        rank_emitter(
            supervisor.metrics, supervisor.admission.counts, supervisor.summaries
        ),
        functools.partial(journal.write, priority=Priority.WARNING),
    )
