"""Batch cancellation shared by single disconnects and failed-reply batches.

cancel_many mutates the supplied Admission queue, priority ledger and compiler
groups. It returns effects to publish positions once after removing all known
disconnected waiters, preserving compiler ownership until ordinary accounting.
"""

import typing as typ

from buildlimits.admission_state import GroupState
from buildlimits.effects import Effect, NotifyQueued, Terminate

if typ.TYPE_CHECKING:
    from buildlimits.admission import Admission


def cancel_many(admission: Admission, request_ids: set[int]) -> list[Effect]:
    """Cancel a batch without repeatedly rebuilding the surviving positions.

    Returns
    -------
    list[Effect]
        Terminations for newly cancelled running groups and one queue update.

    Examples
    --------
    ``cancel_many(admission, {1, 2})`` removes both waiters before notifying any.
    """
    queued = request_ids.intersection(admission.queue)
    if queued:
        admission.queue = type(admission.queue)(
            request for request in admission.queue if request not in queued
        )
        for request in queued:
            del admission.cacheable[request]
            admission.priority.forget(request)
    effects = _cancel_groups(admission, request_ids)
    if queued:
        effects.extend(
            NotifyQueued(request, index)
            for index, request in enumerate(admission.queue)
        )
    return effects


def _cancel_groups(admission: Admission, request_ids: set[int]) -> list[Effect]:
    """Mark owned groups once, retaining their tokens until ordinary collection.

    Returns
    -------
    list[Effect]
        Termination requests for newly cancelled running groups.
    """
    effects: list[Effect] = []
    for group in admission.groups.values():
        if group.request_id in request_ids and not group.cancelled:
            group.cancelled = True
            if group.state is GroupState.RUNNING:
                effects.append(Terminate(group.group_id))
    return effects
