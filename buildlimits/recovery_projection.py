"""Map typed recovery observations to the shared operator JSON fields.

Status and recovery commands use this host-free projection. For example an
idle recovery retains the same phase and rounded retry fields in both replies.
"""

import typing as typ

if typ.TYPE_CHECKING:
    from buildlimits.recovery_outlook import RecoverySnapshot


def recovery_document(snapshot: RecoverySnapshot) -> dict[str, object]:
    """Render shared recovery fields, e.g. idle has phase idle and zero retry time.

    Returns
    -------
    dict[str, object]
        Recovery details using the stable status keys and three-decimal times.
    """
    wait = snapshot.outlook.opens_in
    state = snapshot.state
    now = snapshot.now
    return {
        "phase": state.phase,
        "attempts": state.attempts,
        "last_fault": (
            None if snapshot.diagnostic_text is None else snapshot.diagnostic_text[:400]
        ),
        "retry_in": round(max(0.0, state.next_action - now), 3),
        "cooling_for": round(max(0.0, state.cooling - now), 3),
        "roots_waited": round(state.roots_waited(now), 3),
        "automatic": snapshot.outlook.automatic,
        "opens_in": None if wait is None else round(wait, 3),
        "pending": snapshot.outlook.pending,
    }
