"""Preserve interrupted root evidence across extraction into pure policy.

The generated observation occurs between due retries. Restoring the premise
before the next retry must still leave the old grace unavailable.
"""

import tempfile
from pathlib import Path

import pytest
from cache_recovery_machines import scripted_machine
from hypothesis import given, settings
from hypothesis import strategies as st
from test_recovery_roots_deadline import (
    BUSY,
    FIRST_ATTEMPT_AT_GRACE,
    LAST_ATTEMPT_BEFORE_GRACE,
    QUIET,
    _stopping_with_a_hung_root,
    _tick_each_second,
)


@pytest.mark.parametrize("interruption", ["unknown", "movement"])
@settings(max_examples=20, deadline=None)
@given(offset=st.integers(min_value=541, max_value=659))
def test_a_transient_interruption_during_backoff_resets_grace(
    interruption: str, offset: int
) -> None:
    """A broken premise matters even if it recovers before the next retry."""
    with tempfile.TemporaryDirectory() as directory:
        cache = scripted_machine(Path(directory), [BUSY], roots=2)
        first = _stopping_with_a_hung_root(cache)
        _tick_each_second(cache, first, LAST_ATTEMPT_BEFORE_GRACE)
        previous = cache.machine.state
        if interruption == "movement":
            cache.snapshot[0] = BUSY
        else:
            cache.roots[0] = None
        cache.machine.tick(first + offset)
        assert cache.machine.state.roots_since is None, "continuous proof was lost"
        assert cache.machine.state.attempts == previous.attempts, "no early retry"
        cache.snapshot[0] = QUIET
        cache.roots[0] = 2
        cache.machine.tick(first + FIRST_ATTEMPT_AT_GRACE)
        assert not cache.cache.verbs, "the old deadline cannot authorize a stop"
