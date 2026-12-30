"""Failure reporting accepts bounded diagnostics instead of arbitrary callbacks."""

from threading import Event
from unittest import mock

import pytest

from buildlimits.adapter_lifecycle import RunObservation


@pytest.mark.parametrize("blocked", [False, True])
def test_failure_diagnostic_rejects_arbitrary_callbacks(*, blocked: bool) -> None:
    """Raising and stalled callbacks are rejected without executing either."""
    release = Event()
    callback = mock.Mock(
        side_effect=release.wait if blocked else RuntimeError("observer failed")
    )
    try:
        with pytest.raises(TypeError, match="failure_diagnostic must be concrete"):
            RunObservation(failure_diagnostic=callback)
        callback.assert_not_called()
    finally:
        release.set()
