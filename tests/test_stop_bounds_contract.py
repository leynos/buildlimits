"""The adapter's patience, the drain bound and the stop bound keep a relationship.

A change to one of these numbers must either keep the relationships below or
change them here, deliberately. ADR 018 gives the reasoning.
"""

import re
from pathlib import Path

from buildlimits import adapter
from buildlimits.config import SupervisorConfig
from buildlimits.stop_watch import StopBounds

ROOT = Path(__file__).parents[1]
DRAIN = SupervisorConfig().drain_timeout_seconds
BOUNDS = StopBounds.from_drain_timeout(DRAIN)
# Deployment contracts stay in tests because the domain schedule does not own
# systemd units or adapter retry policy.
SYSTEMD_STOP_TIMEOUT = "infinity"
START_TIMEOUT_MARGIN_SECONDS = 60.0
ADAPTER_RESTART_MARGIN_SECONDS = 60.0


def test_an_adapter_outlasts_the_successors_start_up() -> None:
    """A restart gap ends when the successor is ready, so patience covers it."""
    needed = DRAIN + START_TIMEOUT_MARGIN_SECONDS + ADAPTER_RESTART_MARGIN_SECONDS
    assert needed <= adapter.DEFAULT_UNAVAILABLE_SECONDS, (
        f"{adapter.DEFAULT_UNAVAILABLE_SECONDS}s must cover start-up {needed}s"
    )


def test_the_first_warning_is_the_drain_timeout_and_precedes_adapter_patience() -> None:
    """The operator hears of a slow stop before any adapter's window can end."""
    assert BOUNDS.warn_after == DRAIN, "the first warning is the drain timeout"
    assert BOUNDS.warn_after < adapter.DEFAULT_UNAVAILABLE_SECONDS, (
        "a slow stop is flagged inside the adapters' default patience"
    )


def test_the_stages_are_ordered_and_repeat_within_the_first_one() -> None:
    """Warning precedes blocked, and reports repeat more often than the stages."""
    assert 0 < BOUNDS.interval <= BOUNDS.warn_after < BOUNDS.blocked_after, BOUNDS


def test_the_guide_documents_an_unbounded_unit_stop_timeout() -> None:
    """The users' guide's unit contract keeps ``TimeoutStopSec=infinity``.

    The supervisor's stages are the bound on *reporting*, never on waiting:
    a finite systemd bound would kill a token owner with work unaccounted.
    """
    guide = (ROOT / "docs" / "users-guide.md").read_text(encoding="utf-8")
    expected = rf"^TimeoutStopSec={re.escape(SYSTEMD_STOP_TIMEOUT)}$"
    assert re.search(expected, guide, re.MULTILINE), (
        "the documented unit sets TimeoutStopSec=infinity"
    )
