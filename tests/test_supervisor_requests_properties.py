"""Property tests for stop-stage broadcasts to every queued adapter."""

from unittest import mock

from hypothesis import example, given
from hypothesis import strategies as st

from buildlimits import supervisor_requests
from buildlimits.replies import Queued
from buildlimits.stop_watch import StopStage

_ordinary_error = st.sampled_from((None, OSError, RuntimeError, KeyError))
_attempts = st.lists(st.tuples(st.integers(), _ordinary_error))


@example(attempts=[(7, OSError), (7, KeyError), (8, None)])
@given(attempts=_attempts)
def test_notify_waiters_attempts_each_request_and_counts_every_exception(
    attempts: list[tuple[int, type[Exception] | None]],
) -> None:
    """Every queued request gets its position and every ordinary fault is counted."""
    requests = mock.Mock()
    sent: list[tuple[int, Queued]] = []
    error_types: list[type[Exception]] = []

    def notify(request_id: int, reply: Queued) -> None:
        """Record an attempt and raise the selected ordinary error, if any."""
        index = len(sent)
        sent.append((request_id, reply))
        error_type = attempts[index][1]
        if error_type is not None:
            raise error_type("private transport detail")

    requests.notify.side_effect = notify
    failure_count = supervisor_requests.notify_waiters(
        requests,
        (request_id for request_id, _error in attempts),
        StopStage.BLOCKED,
        on_failure=error_types.append,
    )

    expected = [
        (request_id, Queued(position, StopStage.BLOCKED.value))
        for position, (request_id, _error) in enumerate(attempts)
    ]
    expected_errors = [
        error_type for _request_id, error_type in attempts if error_type is not None
    ]
    assert sent == expected, "each queued request is tried once in queue order"
    assert failure_count == len(expected_errors), "each ordinary fault is counted"
    assert error_types == expected_errors, "the failure sink sees each exception class"
