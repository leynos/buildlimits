"""Keep recovery policy state and adapter diagnostics on the supervisor turn."""

import dataclasses as dc

from buildlimits import recovery_policy as policy_core


@dc.dataclass(slots=True)
class Transaction:
    """Driver-owned state cell read by recovery guidance and the watch."""

    diagnostic_text: str | None = dc.field(default=None, kw_only=True)
    policy: str
    initial_state: dc.InitVar[policy_core.State | None] = None
    _state: policy_core.State = dc.field(init=False)

    def __post_init__(self, initial_state: policy_core.State | None) -> None:
        """Start from an explicit snapshot, e.g. State("stopping") on replay."""
        self._state = initial_state or policy_core.State()

    def commit(self, state: policy_core.State) -> None:
        """Publish a snapshot without transition validation or synchronization.

        The supervisor invokes the driver synchronously on its event-loop turn.
        This cell itself supplies no concurrency or transition guarantee.
        """
        self._state = state
        if state.last_fault is None:
            self.diagnostic_text = None

    @property
    def state(self) -> policy_core.State:
        """The immutable snapshot currently shared with readers."""
        return self._state
