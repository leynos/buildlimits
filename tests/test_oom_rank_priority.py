"""A refused OOM ranking is reported at warning priority."""

import typing as typ

from priority_capture import capture_lines

from buildlimits import journal, oom_rank
from buildlimits.journal_priority import Priority

if typ.TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_the_refusal_line_is_a_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The ranker's default writer marks its one failure line as a warning."""
    written = capture_lines(monkeypatch, journal)
    ranker = oom_rank.warning_ranker(proc_root=tmp_path)

    assert ranker.rank(4242, 800, group_id="g1") is False, "no such process"

    assert [priority for _, priority in written] == [Priority.WARNING], written
