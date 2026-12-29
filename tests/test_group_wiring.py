"""Check compiler composition's stop observation independently of supervisor state."""

import pytest

from buildlimits.group_wiring import stop_mode


@pytest.mark.parametrize(
    ("immediate", "graceful", "expected"),
    [
        (False, False, "none"),
        (False, True, "graceful"),
        (True, False, "immediate"),
        (True, True, "immediate"),
    ],
)
def test_stop_mode_reads_explicit_flags(
    *, immediate: bool, graceful: bool, expected: str
) -> None:
    """The strongest requested stop mode wins using only the supplied observations."""
    assert stop_mode(lambda: immediate, lambda: graceful) == expected, (
        "an immediate stop takes priority over a graceful request"
    )
