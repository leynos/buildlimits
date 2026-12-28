"""Generated failed-reply batches preserve queue order and group ownership."""

import dataclasses as dc
import selectors

from hypothesis import given
from hypothesis import strategies as st
from request_helpers import compile_request

from buildlimits.admission import Admission
from buildlimits.admission_cancellation import cancel_many
from buildlimits.admission_state import Group, GroupState
from buildlimits.attributes import AttributePlan
from buildlimits.effects import NotifyQueued, Terminate
from buildlimits.pending_request import Pending
from buildlimits.requesters import Requests
from buildlimits.supervisor_requests import cancel_failed, retire_failed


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


def _pending(request_id: int, *, group_id: str | None = None) -> Pending:
    """Build a real request record for the cancellation boundary."""
    return Pending(
        request_id,
        None,
        compile_request(),
        [],
        AttributePlan(0o22, 0, {}),
        arrived=0.0,
        group_id=group_id,
    )


def _expected_terminations(admission: Admission, failed: set[int]) -> list[Terminate]:
    """Only running groups newly marked cancelled need termination."""
    return [
        Terminate(group.group_id)
        for group in admission.groups.values()
        if group.request_id in failed
        and not group.cancelled
        and group.state is GroupState.RUNNING
    ]


@given(batch=_batches())
def test_batch_preserves_order_and_terminates_once(
    batch: tuple[Admission, set[int]],
) -> None:
    """Only newly cancelled running groups need a termination effect."""
    admission, failed = batch
    survivors = [rid for rid in admission.queue if rid not in failed]
    removed = len(survivors) != len(admission.queue)
    preferred = admission.priority.preferred - failed
    expected = _expected_terminations(admission, failed)
    expected_groups = {
        group_id: dc.replace(
            group, cancelled=group.cancelled or group.request_id in failed
        )
        for group_id, group in admission.groups.items()
    }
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
    terminated = [e for e in effects if isinstance(e, Terminate)]
    assert terminated == expected, "terminate only newly cancelled running groups"
    assert admission.groups == expected_groups, (
        "only cancellation flags may change, preserving group identity, tokens and state"
    )
    assert not cancel_many(admission, failed), "repeated batches produce no effects"


@given(batch=_batches())
def test_failed_replies_preserve_grouped_requesters(
    batch: tuple[Admission, set[int]],
) -> None:
    """Connection failure cannot release metadata needed for group accounting."""
    admission, failed = batch
    with selectors.DefaultSelector() as selector:
        requests = Requests(selector, clock=lambda: 0.0)
        for request_id in admission.queue:
            requests.pending[request_id] = _pending(request_id)
        for group_id, group in admission.groups.items():
            requests.pending[group.request_id] = _pending(
                group.request_id, group_id=group_id
            )
        requests.failed_replies = failed.copy()

        failed_pending = failed.intersection(requests.pending)
        terminated = _expected_terminations(admission, failed_pending)
        survivors = [rid for rid in admission.queue if rid not in failed_pending]
        changed_queue = len(survivors) != len(admission.queue)
        expected_effects = terminated + (
            [NotifyQueued(rid, index) for index, rid in enumerate(survivors)]
            if changed_queue
            else []
        )
        retained = set(requests.pending) - failed_pending.intersection(admission.queue)

        pending_before = set(requests.pending)
        failures_before = requests.failed_replies.copy()
        effects = cancel_failed(requests, admission)
        assert set(requests.pending) == pending_before, (
            "planning never closes a requester"
        )
        assert requests.failed_replies == failures_before, "retirement is explicit"
        retire_failed(requests, failures_before)

    assert effects == expected_effects, "return effects for the caller to apply"
    assert set(requests.pending) == retained, (
        "only failed ungrouped requesters are forgotten"
    )
    assert not requests.failed_replies, "processed failures include stale connections"
