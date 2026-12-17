"""A retained drain past the stale limit reaches warning even when none opens.

Tokens held for visible cache work are routine for seconds. Held past the stale
limit they are a fault. When the automatic transaction opens for them, opening
already warns. When it cannot (the manual policy, or no request waiting), the
hold would otherwise stay at info and never appear in ``journalctl -p warning``,
so the machine writes one warning for the unbroken retention instead.
"""

import typing as typ

import pytest
from cache_recovery_machines import scripted_machine, tick_phase
from cache_recovery_scenarios import retained_counts
from priority_capture import capture_lines

from buildlimits import cache_recovery, recovery_guidance
from buildlimits.admission_state import Counts
from buildlimits.journal_priority import Priority

if typ.TYPE_CHECKING:
    from pathlib import Path

STALE_LIMIT_SECONDS = 300.0
_NO_WAITER = Counts(0, 4, 3, 0, 1, capacity=4, cached_moving=3)


def _warnings(lines: list[tuple[str, Priority]]) -> list[str]:
    """Pick the warning lines out of everything written."""
    return [text for text, priority in lines if priority is Priority.WARNING]


@pytest.mark.parametrize(
    ("counts", "policy"),
    [
        pytest.param(_NO_WAITER, "starved", id="no request waiting"),
        pytest.param(retained_counts(cached_moving=3), "manual", id="manual policy"),
    ],
)
def test_a_stale_hold_that_cannot_open_warns_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    counts: Counts,
    policy: str,
) -> None:
    """Nothing opens, so the retention itself is written at warning, once."""
    lines = capture_lines(monkeypatch, cache_recovery, recovery_guidance)
    cache = scripted_machine(tmp_path, [counts], roots=2)
    cache.machine.policy = policy
    tick_phase(cache, 0.0)
    assert tick_phase(cache, STALE_LIMIT_SECONDS - 1.0) == "idle", "nothing opens"
    assert not _warnings(lines), "a young hold is routine"
    assert tick_phase(cache, STALE_LIMIT_SECONDS) == "idle", "still nothing opens"
    assert "held for visible cache work" in "".join(_warnings(lines)), lines
    tick_phase(cache, STALE_LIMIT_SECONDS + 5.0)
    assert len(_warnings(lines)) == 1, "one warning per unbroken retention"


def test_a_hold_that_breaks_and_returns_warns_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each unbroken retention earns its own warning."""
    lines = capture_lines(monkeypatch, cache_recovery, recovery_guidance)
    cache = scripted_machine(tmp_path, [_NO_WAITER], roots=2)
    tick_phase(cache, 0.0)
    tick_phase(cache, STALE_LIMIT_SECONDS)
    cache.snapshot[0] = Counts(0, 3, 3, 0, 0, capacity=4, cached_moving=3)
    tick_phase(cache, STALE_LIMIT_SECONDS + 1.0)
    cache.snapshot[0] = _NO_WAITER
    later = STALE_LIMIT_SECONDS + 10.0
    tick_phase(cache, later)
    tick_phase(cache, later + STALE_LIMIT_SECONDS)
    assert len(_warnings(lines)) == 2, lines


def test_a_stale_hold_that_opens_recovery_adds_no_second_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The opening line is the warning when recovery does open."""
    lines = capture_lines(monkeypatch, cache_recovery, recovery_guidance)
    cache = scripted_machine(tmp_path, [retained_counts(cached_moving=3)], roots=2)
    tick_phase(cache, 0.0)
    assert tick_phase(cache, STALE_LIMIT_SECONDS) == "quiescing", "age opens it"
    warned = _warnings(lines)
    assert len(warned) == 1, lines
    assert "recovery of the managed cache" in warned[0], lines
