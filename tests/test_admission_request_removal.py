"""Queue removal maintains admission-owned request and priority state."""

from buildlimits.admission import Admission
from buildlimits.admission_selection import Priority


def test_removal_keeps_queue_and_ledgers_in_step() -> None:
    """Removing known waiters preserves survivors and ignores unknown requests."""
    state = Admission(priority=Priority(max_bypass=2))
    state.submit(1, cacheable=True, preferred=True)
    state.submit(2, cacheable=False)
    state.submit(3, preferred=True)
    removed = state.remove_requests({1, 3, 99})
    assert removed == {1, 3}, "only queued requests were removed"
    assert list(state.queue) == [2], "survivors retain their position"
    assert state.cacheable == {2: False}, "cache policy covers exactly the queue"
    assert not state.priority.preferred, "removed preference cannot affect selection"
    assert not state.priority.bypass, "removed bypass counts cannot survive"
    assert state.remove_requests({1, 99}) == set(), "removal is idempotent"
