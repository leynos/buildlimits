"""Ranking an admitted compile above the control plane for the OOM killer.

The supervisor writes a higher ``oom_score_adj`` to each launch child while it
waits at its barrier, so the compiler and everything it starts inherits the
score. These tests drive that write against a stand-in ``/proc`` and through
:meth:`buildlimits.groups.Groups.place`; the real kernel is exercised by the
systemd acceptance scenario.
"""

import dataclasses as dc
import errno
import selectors
import sys
import tempfile
import types
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from broken_stream import broken_stream
from hypothesis import given
from hypothesis import strategies as st
from request_helpers import launch_pending
from test_users_guide_examples import _marked_example

from buildlimits import cgroups, config, launch, oom_rank
from buildlimits.config import SupervisorConfig
from buildlimits.groups import Groups

if typ.TYPE_CHECKING:
    from buildlimits.requesters import Pending
    from buildlimits.systemd import UserManager

CHILD_PID = 4242
SCORE_RANGE = st.integers(min_value=oom_rank.MIN_SCORE, max_value=oom_rank.MAX_SCORE)


def _score_file(proc_root: Path, pid: int, value: int) -> Path:
    """Create one process's ``oom_score_adj`` file under a stand-in ``/proc``."""
    path = proc_root / str(pid) / "oom_score_adj"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{value}\n", encoding="ascii")
    return path


@pytest.fixture
def proc_root(tmp_path: Path) -> Path:
    """Provide a stand-in ``/proc`` the test hands to the ranking explicitly."""
    root = tmp_path / "proc"
    root.mkdir()
    return root


def test_the_default_score_outranks_the_control_plane() -> None:
    """The default sits well above the user manager's floor of 100."""
    assert oom_rank.DEFAULT_SCORE == 800, "the issue's documented default"
    assert config.SupervisorConfig().compiler_oom_score_adj == 800, (
        "the supervisor configuration defaults to the documented score"
    )


@pytest.mark.parametrize(
    ("current", "expected"),
    [(100, "800"), (900, "900"), (800, "800")],
    ids=["below-is-raised", "above-is-left-alone", "equal-is-left-alone"],
)
def test_a_score_is_raised_and_never_lowered(
    proc_root: Path, current: int, expected: str
) -> None:
    """A child inheriting the control plane's score is raised; a higher one stays.

    Lowering needs privilege, so a score already at or above the target is not
    rewritten.
    """
    path = _score_file(proc_root, CHILD_PID, current)
    oom_rank.raise_score(CHILD_PID, 800, proc_root=proc_root)
    assert path.read_text(encoding="ascii").strip() == expected, (
        "the child ranks at the larger of its score and the target"
    )


def test_a_missing_process_is_an_os_error(proc_root: Path) -> None:
    """A process that cannot be read surfaces as the error the caller handles."""
    with pytest.raises(OSError, match="oom_score_adj"):
        oom_rank.raise_score(CHILD_PID, 800, proc_root=proc_root)


@given(current=SCORE_RANGE, target=SCORE_RANGE)
def test_the_score_is_never_lowered_and_reaches_the_target(
    current: int, target: int
) -> None:
    """Whatever the starting score, the result is the larger of it and the target."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = _score_file(root, CHILD_PID, current)
        oom_rank.raise_score(CHILD_PID, target, proc_root=root)
        assert int(path.read_text(encoding="ascii")) == max(current, target), (
            "the score is raised to the target and never lowered"
        )


def test_a_failed_write_is_reported_once(proc_root: Path) -> None:
    """A persistent failure names its cause once, not on every compile."""
    lines: list[str] = []
    ranker = oom_rank.OomRanker(log=lines.append, proc_root=proc_root)

    first = ranker.rank(CHILD_PID, 800, group_id="g1")
    second = ranker.rank(CHILD_PID, 800, group_id="g2")

    assert (first, second) == (False, False), "neither compile was ranked"
    assert len(lines) == 1, lines
    assert "g1" in lines[0], "the line names the first group affected"
    assert "800" in lines[0], "the line names the score it could not set"
    assert "inherited score" in lines[0], "the line says the compile still runs"


def test_a_successful_write_is_silent(proc_root: Path) -> None:
    """A ranked compile writes nothing to the journal."""
    _score_file(proc_root, CHILD_PID, 100)
    lines: list[str] = []
    assert (
        oom_rank.OomRanker(log=lines.append, proc_root=proc_root).rank(
            CHILD_PID, 800, group_id="g1"
        )
        is True
    ), "the compile was ranked"
    assert not lines, lines


@dc.dataclass(frozen=True, slots=True)
class _Request:
    """One ranking a double was asked for."""

    pid: int
    target: int
    group_id: str


@dc.dataclass(slots=True)
class _RecordingRanker:
    """Stands in for the ranker, recording each request."""

    outcome: bool = True
    calls: list[_Request] = dc.field(default_factory=list)

    def rank(self, pid: int, target: int, *, group_id: str) -> bool:
        """Record the request and report the scripted outcome."""
        self.calls.append(_Request(pid, target, group_id))
        return self.outcome


@dc.dataclass(slots=True)
class _Child:
    """A held launch child with a fixed identifier."""

    pid: int = CHILD_PID


def _placed(
    selector: selectors.BaseSelector,
    monkeypatch: pytest.MonkeyPatch,
    ranker: _RecordingRanker,
    score: int = 650,
) -> tuple[Groups, Pending]:
    """Build groups whose next placement succeeds with a scripted ranker."""
    monkeypatch.setattr(launch, "spawn_held", lambda _spec: _Child())
    monkeypatch.setattr(cgroups, "wait_for_membership", lambda *_args: True)
    groups = Groups(
        SupervisorConfig(compiler_oom_score_adj=score),
        typ.cast("UserManager", types.SimpleNamespace(start_scope=lambda *_args: None)),
        selector,
        lambda: 0.0,
    )
    groups.slice_dir = Path("/sys/fs/cgroup/compilers.slice")
    groups.oom_ranker = typ.cast("oom_rank.OomRanker", ranker)
    return groups, launch_pending(("rustc", "-vV"), cacheable=False)


def test_placement_ranks_the_launch_child_at_the_configured_score(
    monkeypatch: pytest.MonkeyPatch, selector: selectors.BaseSelector
) -> None:
    """The held child is ranked with the configured score before it is released."""
    ranker = _RecordingRanker()
    groups, entry = _placed(selector, monkeypatch, ranker)

    assert groups.place(entry, "g1", cached=False) is not None, "the group was placed"
    assert ranker.calls == [_Request(CHILD_PID, 650, "g1")], ranker.calls


@pytest.mark.parametrize("cached", [False, True], ids=["direct", "cached"])
def test_a_failed_ranking_does_not_stop_the_compile(
    monkeypatch: pytest.MonkeyPatch, selector: selectors.BaseSelector, *, cached: bool
) -> None:
    """A score that cannot be raised leaves the compile running at its own."""
    ranker = _RecordingRanker(outcome=False)
    groups, entry = _placed(selector, monkeypatch, ranker)

    running = groups.place(entry, "g1", cached=cached)

    assert running is not None, "an unranked compile is still admitted"
    assert "g1" in groups.running, "the group is tracked as running"
    assert ranker.calls, "the ranking was attempted"


def test_a_placement_raises_the_held_child_through_the_injected_proc_root(
    monkeypatch: pytest.MonkeyPatch, selector: selectors.BaseSelector, proc_root: Path
) -> None:
    """A real ranker given a stand-in ``/proc`` writes the configured score."""
    path = _score_file(proc_root, CHILD_PID, 100)
    groups, entry = _placed(selector, monkeypatch, _RecordingRanker())
    groups.oom_ranker = oom_rank.OomRanker(proc_root=proc_root)

    assert groups.place(entry, "g1", cached=False) is not None, "the group was placed"
    assert path.read_text(encoding="ascii").strip() == "650", (
        "the held child was raised to the configured score"
    )


def test_an_unwritable_journal_does_not_fail_the_ranking(
    monkeypatch: pytest.MonkeyPatch, proc_root: Path
) -> None:
    """The diagnostic is best effort: a closed journal costs only the line."""
    monkeypatch.setattr(sys, "stderr", broken_stream())
    ranker = oom_rank.OomRanker(proc_root=proc_root)

    assert ranker.rank(CHILD_PID, 800, group_id="g1") is False, (
        "a refused write is reported as unranked, never raised"
    )


def test_an_unwritable_journal_does_not_stop_a_placement(
    monkeypatch: pytest.MonkeyPatch, selector: selectors.BaseSelector, proc_root: Path
) -> None:
    """A refused score and a closed journal still launch and register the child."""
    groups, entry = _placed(selector, monkeypatch, _RecordingRanker())
    groups.oom_ranker = oom_rank.OomRanker(proc_root=proc_root)
    monkeypatch.setattr(sys, "stderr", broken_stream())

    running = groups.place(entry, "g1", cached=False)

    assert running is not None, "the placement is not aborted by the diagnostic"
    assert groups.running["g1"] is running, "and the held child is tracked"


def test_the_guides_journal_line_is_the_one_the_ranker_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The published example is the ranker's first-failure diagnostic."""
    refusal = PermissionError(errno.EACCES, "Permission denied")
    monkeypatch.setattr(oom_rank, "raise_score", mock.Mock(side_effect=refusal))
    lines: list[str] = []

    oom_rank.OomRanker(log=lines.append).rank(CHILD_PID, 800, group_id="7")

    published = _marked_example("buildlimits-oom-rank-journal-line", "plaintext")
    assert lines == [published], (lines, published)
