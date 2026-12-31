"""A drain's journal lines are written at the priority that matches their meaning.

Tokens held for work that is still visible are routine on a busy host, where a
cancelled build leaves a compiler tree for seconds. Only a token held past the
stale threshold is a fault, and recovery opening for it already warns. So the
retention line stays at info, and the release line is a notice.
"""

from test_server_drain_ports import FakeProbe, Fakes, _release, _release_one

from buildlimits.cache_backend import DrainObservation
from buildlimits.journal_priority import Priority


def test_a_retention_line_is_routine_not_a_warning() -> None:
    """Holding a token for visible work does not appear in ``-p warning``."""
    fakes = Fakes(now=[0.0])
    _release(fakes, FakeProbe(DrainObservation(1, is_verified_empty=False)))
    lines = fakes.journal.lines
    assert sum(line.startswith("holding tokens for ") for line in lines) == 1, (
        "exactly one retention notice accompanies the settlement transition"
    )
    assert fakes.journal.priorities == [Priority.INFO, Priority.INFO], (
        "a routine retention is below warning priority"
    )


def test_a_release_line_is_a_notice() -> None:
    """Tokens returned for detached work are written at notice priority."""
    fakes, _, _ = _release_one()
    assert fakes.journal.priorities == [Priority.INFO, Priority.NOTICE], (
        "the release is a notice"
    )
