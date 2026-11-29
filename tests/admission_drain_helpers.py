"""Release the server-drain groups one reading selects.

The production command takes its selection from
:func:`buildlimits.server_drain.drain_decision`. Tests that drive admission
directly use this helper to make the same selection before applying it, so the
capability rule lives in one place and the command only carries it out.
"""

import typing as typ

from buildlimits import server_release

if typ.TYPE_CHECKING:
    from buildlimits.admission import Admission, Effect


def release_for(admission: Admission, active_compiles: int) -> list[Effect]:
    """Release the groups the capacity rule selects for one reading.

    Parameters
    ----------
    admission : Admission
        The admission ledger to read and release from.
    active_compiles : int
        Visible compiler trees in the detached cache.

    Returns
    -------
    list[Effect]
        The release's effects.
    """
    selected = server_release.releasable(admission.groups.values(), active_compiles)
    return admission.release_drained(selected)
