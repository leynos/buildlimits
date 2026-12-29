"""Failed queue replies cannot multiply stop-report work per cancellation."""

from pathlib import Path
from unittest import mock

import pytest
from graceful_stop_helpers import build_running
from request_helpers import crate_pending

from buildlimits import supervisor as supervisor_app
from buildlimits.replies import Queued
from buildlimits.requesters import Requests


def test_mixed_failed_queue_batches_position_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One thousand failures update responsive waiters once before reporting."""
    now = 0.0
    supervisor, groups = build_running(tmp_path, lambda: now)
    replies = []
    monkeypatch.setattr(
        Requests,
        "notify",
        lambda self, request, reply: replies.append((request, reply)),
    )
    line = mock.Mock()
    monkeypatch.setattr(supervisor_app, "log", line)
    try:
        supervisor.request_graceful_stop()
        supervisor._tick()
        line.reset_mock()
        now = 600.0
        for number in range(2, 2002):
            supervisor.requests.pending[number] = crate_pending(number)
            supervisor.admission.submit(number)
        failed = set(range(2, 1002))
        supervisor.requests.failed_replies.update(failed)
        supervisor._tick()
        assert len(replies) == 2000, (
            "responsive waiters receive an accounting update and a progress update"
        )
        assert not failed.intersection(supervisor.requests.pending), (
            "failed requests are forgotten"
        )
        assert len(supervisor.admission.queue) == 1000, (
            "responsive waiters retain their requests"
        )
        assert not groups.terminated, "queued cleanup cancels no running compiler"
        assert [reply.position for _, reply in replies[-1000:]] == list(range(1000)), (
            "reports retain current queue positions"
        )
        assert line.call_count == 1, "the same turn reaches the blocked report"
        assert all(
            isinstance(reply, Queued) and reply.stop_stage == "blocked"
            for _, reply in replies
        ), "responsive waiters see the current stop stage"
    finally:
        supervisor.selector.close()


def test_cascading_failures_preserve_running_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """New send failures are drained and grouped requests retain their tokens."""
    supervisor, groups = build_running(tmp_path, lambda: 0.0)

    def notify(self: Requests, request: int, reply: Queued) -> None:
        """Simulate a second waiter failing during the position broadcast."""
        if request == 3:
            self.failed_replies.add(request)

    monkeypatch.setattr(Requests, "notify", notify)
    try:
        for number in (2, 3, 4):
            supervisor.requests.pending[number] = crate_pending(number)
            supervisor.admission.submit(number)
        supervisor.requests.failed_replies.update({1, 2, 999})
        supervisor._failed_replies()
        assert list(supervisor.admission.queue) == [4], (
            "only the responsive waiter remains"
        )
        assert not supervisor.requests.failed_replies, (
            "drain cascading and unknown failures"
        )
        assert groups.terminated == ["g1"], (
            "terminate a disconnected running group once"
        )
        assert supervisor.admission.counts().held == 1, (
            "retain ownership until the group drains"
        )
        assert 1 in supervisor.requests.pending, "keep grouped metadata for accounting"
        assert (
            2 not in supervisor.requests.pending
            and 3 not in supervisor.requests.pending
        ), "forget ungrouped failed waiters"
        supervisor.requests.failed_replies.add(1)
        supervisor._failed_replies()
        assert groups.terminated == ["g1"], "repeated failure cannot terminate twice"
    finally:
        supervisor.selector.close()


@pytest.mark.parametrize("binding", ["port", "sinks"])
@pytest.mark.parametrize("accounting_fails", [False, True])
def test_report_binding_failure_preserves_accounting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    binding: str,
    accounting_fails: bool,
) -> None:
    """A broken report binding leaves accounting and compiler ownership intact."""
    supervisor, groups = build_running(tmp_path, lambda: 0.0)
    fault = OSError("accounting")
    accounting = mock.Mock(side_effect=fault if accounting_fails else None)
    monkeypatch.setattr(supervisor, "_advance_tick", accounting)
    owner, name = (
        (supervisor, "_report_port")
        if binding == "port"
        else (supervisor_app.stop_report_wiring, "sinks")
    )
    monkeypatch.setattr(owner, name, mock.Mock(side_effect=ValueError("private")))
    monkeypatch.setattr(supervisor_app, "log", mock.Mock())
    try:
        if accounting_fails:
            with pytest.raises(OSError, match="accounting") as raised:
                supervisor._tick()
            assert raised.value is fault, "retain the original accounting exception"
        else:
            supervisor._tick()
        accounting.assert_called_once_with()
        assert supervisor.exit_status is None, "retain supervisor ownership"
        assert not groups.terminated, "reporting cannot cancel the compiler"
    finally:
        supervisor.selector.close()
