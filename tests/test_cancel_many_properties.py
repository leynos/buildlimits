"""Generated failed-reply batches preserve queue order and group ownership."""

import typing as typ
from types import SimpleNamespace

from hypothesis import given
from hypothesis import strategies as st

from buildlimits.admission import Admission
from buildlimits.admission_cancellation import cancel_many
from buildlimits.admission_state import Group, GroupState
from buildlimits.effects import NotifyQueued, Terminate
from buildlimits.supervisor_requests import cancel_failed

if typ.TYPE_CHECKING:
    from buildlimits.supervisor import Supervisor


@st.composite
def _batches(draw: st.DrawFn) -> tuple[Admission, set[int]]:
    """Draw disjoint waiters and groups with arbitrary failures and stale IDs."""
    requests = draw(st.lists(st.integers(1, 100), unique=True, max_size=24))
    split = draw(st.integers(0, len(requests)))
    admission = Admission()
    for request in requests[:split]:
        admission.submit(request, preferred=draw(st.booleans()))
        admission.priority.bypass[request] = draw(st.integers(0, 3))
    for request in requests[split:]:
        key = f"g{request}"
        admission.groups[key] = Group(
            key,
            request,
            bytes([request]),
            cached=True,
            state=draw(st.sampled_from(GroupState)),
            cancelled=draw(st.booleans()),
        )
    return admission, draw(st.sets(st.sampled_from([*requests, 101])))


@given(batch=_batches())
def test_batch_preserves_order_and_terminates_once(
    batch: tuple[Admission, set[int]],
) -> None:
    """Only newly cancelled running groups need a termination effect."""
    admission, failed = batch
    survivors = [rid for rid in admission.queue if rid not in failed]
    removed = len(survivors) != len(admission.queue)
    preferred = admission.priority.preferred - failed
    expected = sorted(
        group.group_id
        for group in admission.groups.values()
        if group.request_id in failed
        and not group.cancelled
        and group.state is GroupState.RUNNING
    )
    effects = cancel_many(admission, failed)
    assert list(admission.queue) == survivors, "survivors retain their relative order"
    assert set(admission.cacheable) == set(survivors), (
        "only waiters retain cache policy"
    )
    assert admission.priority.preferred == preferred, "forget cancelled preferences"
    assert set(admission.priority.bypass) == set(survivors), "forget cancelled bypasses"
    notices = [effect for effect in effects if isinstance(effect, NotifyQueued)]
    positions = [NotifyQueued(rid, index) for index, rid in enumerate(survivors)]
    assert notices == (positions if removed else []), "publish changed positions once"
    terminated = sorted(e.group_id for e in effects if isinstance(e, Terminate))
    assert terminated == expected, "terminate only newly cancelled running groups"
    assert not cancel_many(admission, failed), "repeated batches produce no effects"


@given(batch=_batches())
def test_failed_replies_preserve_grouped_requesters(
    batch: tuple[Admission, set[int]],
) -> None:
    """Connection failure cannot release metadata needed for group accounting."""
    admission, failed = batch
    pending = {rid: SimpleNamespace(group_id=None) for rid in admission.queue}
    for key, group in admission.groups.items():
        pending[group.request_id] = SimpleNamespace(group_id=key)
    retained = set(pending) - failed.intersection(admission.queue)
    requests = SimpleNamespace(
        pending=pending, failed_replies=failed.copy(), cancel_queued=pending.pop
    )
    supervisor = SimpleNamespace(
        admission=admission, requests=requests, _apply=lambda _effects: None
    )
    cancel_failed(typ.cast("Supervisor", supervisor))
    assert set(pending) == retained, "only failed ungrouped requesters are forgotten"
    assert not requests.failed_replies, "processed failures include stale connections"
