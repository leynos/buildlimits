"""Ranking an admitted compile above the control plane for the OOM killer.

The supervisor writes a higher ``oom_score_adj`` to each launch child while it
waits at its barrier, so the compiler and everything it starts inherits the
score. These tests drive that write against a stand-in ``/proc`` and through
:meth:`buildlimits.groups.Groups.place`; the real kernel is exercised by the
systemd acceptance scenario.
"""

import dataclasses as dc
import errno
import os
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
from buildlimits.groups import Groups, Running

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


@pytest.mark.parametrize(
    ("inherited", "expected"), [(-500, "0"), (0, "0"), (100, "100")]
)
def test_a_target_of_zero_raises_only_a_negative_score(
    proc_root: Path, inherited: int, expected: str
) -> None:
    """The lowest setting leaves a score of zero or more alone."""
    path = _score_file(proc_root, CHILD_PID, inherited)

    oom_rank.raise_score(CHILD_PID, 0, proc_root=proc_root)

    # Unlike the kernel's file, a plain one keeps the tail of a longer old value.
    written, *_tail = path.read_text(encoding="ascii").splitlines()
    assert written == expected, f"{inherited} must become {expected}"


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


def test_an_unreadable_process_is_reported_once(proc_root: Path) -> None:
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


class _RefusedWrite:
    """Makes the open or the write of one score file fail like a refusing kernel."""

    def __init__(self, path: Path, step: str) -> None:
        """Remember the file to refuse and which step refuses it."""
        self.path = path
        self.step = step
        self.real_open = os.open
        self.real_write = os.write
        self.descriptor: int | None = None

    def open(self, file: Path, flags: int, *args: int) -> int:
        """Refuse a write-open of the score file, or remember its descriptor."""
        if Path(file) == self.path and flags & os.O_WRONLY:
            if self.step == "open":
                raise PermissionError(errno.EACCES, "Permission denied")
            self.descriptor = self.real_open(file, flags, *args)
            return self.descriptor
        return self.real_open(file, flags, *args)

    def write(self, descriptor: int, data: bytes) -> int:
        """Refuse a write to the score file's descriptor."""
        if descriptor == self.descriptor:
            raise PermissionError(errno.EACCES, "Permission denied")
        return self.real_write(descriptor, data)


@pytest.fixture(params=["open", "write"])
def refused_score(
    request: pytest.FixtureRequest, proc_root: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Provide a readable score file at 100 whose raise the kernel refuses."""
    path = _score_file(proc_root, CHILD_PID, 100)
    refusal = _RefusedWrite(path, request.param)
    monkeypatch.setattr(oom_rank.os, "open", refusal.open)
    monkeypatch.setattr(oom_rank.os, "write", refusal.write)
    return path


def test_a_refused_write_is_an_os_error_and_leaves_the_score(
    refused_score: Path, proc_root: Path
) -> None:
    """A score the kernel will not raise surfaces as the error the caller handles."""
    with pytest.raises(OSError, match="Permission denied") as raised:
        oom_rank.raise_score(CHILD_PID, 800, proc_root=proc_root)

    assert raised.value.errno == errno.EACCES, "the refusal keeps its cause"
    assert refused_score.read_text(encoding="ascii").strip() == "100", (
        "a refused raise leaves the inherited score"
    )


def test_a_refused_write_is_reported_once_and_does_not_rank(
    refused_score: Path, proc_root: Path
) -> None:
    """The ranker turns a refused write into ``False`` and one journal line."""
    del refused_score
    lines: list[str] = []
    ranker = oom_rank.OomRanker(log=lines.append, proc_root=proc_root)

    results = [ranker.rank(CHILD_PID, 800, group_id=f"g{n}") for n in (1, 2)]

    assert results == [False, False], "a refused write never reports success"
    assert ranker.failures == 2, "every refusal is counted"
    assert len(lines) == 1, lines
    assert "Permission denied" in lines[0], "the line names the cause"


@pytest.fixture
def garbled_proc_root(proc_root: Path) -> Path:
    """Provide a stand-in ``/proc`` whose score file holds no number."""
    path = proc_root / str(CHILD_PID) / "oom_score_adj"
    path.parent.mkdir()
    path.write_text("abc\n", encoding="ascii")
    return proc_root


def test_an_unparsable_score_is_an_invalid_argument_error(
    garbled_proc_root: Path,
) -> None:
    """Content that is not a score is an ``EINVAL`` ``OSError``, never a ``ValueError``."""
    with pytest.raises(OSError, match="unreadable score") as raised:
        oom_rank.raise_score(CHILD_PID, 800, proc_root=garbled_proc_root)

    assert raised.value.errno == errno.EINVAL, "the wrapped error names EINVAL"


def test_an_unparsable_score_does_not_escape_the_ranker(
    garbled_proc_root: Path,
) -> None:
    """A ``ValueError`` from the kernel's file would otherwise fail the launch."""
    lines: list[str] = []
    ranker = oom_rank.OomRanker(log=lines.append, proc_root=garbled_proc_root)

    assert ranker.rank(CHILD_PID, 800, group_id="g1") is False, "the child is unranked"
    assert ranker.failures == 1, "the failure is counted"
    assert len(lines) == 1, lines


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


@pytest.mark.parametrize("cached", [False, True], ids=["direct", "cached"])
def test_placement_ranks_the_launch_child_at_the_configured_score(
    monkeypatch: pytest.MonkeyPatch, selector: selectors.BaseSelector, *, cached: bool
) -> None:
    """The held child is ranked with the configured score on either path."""
    ranker = _RecordingRanker()
    groups, entry = _placed(selector, monkeypatch, ranker)

    assert isinstance(groups.place(entry, "g1", cached=cached), Running), (
        "the group was placed"
    )
    assert ranker.calls == [_Request(CHILD_PID, 650, "g1")], ranker.calls


@pytest.mark.parametrize("cached", [False, True], ids=["direct", "cached"])
def test_a_failed_ranking_does_not_stop_the_compile(
    monkeypatch: pytest.MonkeyPatch, selector: selectors.BaseSelector, *, cached: bool
) -> None:
    """A score that cannot be raised leaves the compile running at its own."""
    ranker = _RecordingRanker(outcome=False)
    groups, entry = _placed(selector, monkeypatch, ranker)

    running = groups.place(entry, "g1", cached=cached)

    assert isinstance(running, Running), "an unranked compile is still admitted"
    assert "g1" in groups.running, "the group is tracked as running"
    assert ranker.calls, "the ranking was attempted"


def test_a_placement_raises_the_held_child_through_the_injected_proc_root(
    monkeypatch: pytest.MonkeyPatch, selector: selectors.BaseSelector, proc_root: Path
) -> None:
    """A real ranker given a stand-in ``/proc`` writes the configured score."""
    path = _score_file(proc_root, CHILD_PID, 100)
    groups, entry = _placed(selector, monkeypatch, _RecordingRanker())
    groups.oom_ranker = oom_rank.warning_ranker(proc_root=proc_root)

    assert isinstance(groups.place(entry, "g1", cached=False), Running), (
        "the group was placed"
    )
    assert path.read_text(encoding="ascii").strip() == "650", (
        "the held child was raised to the configured score"
    )


# Under systemd the probe inspects the stream's descriptor, so a test of the
# unwritable journal names a journal stream and the double must answer like a
# stream with none.
_NAMED_JOURNAL_STREAM = ("JOURNAL_STREAM", "8:12345")


def _close_journal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace standard error with a stream whose reader has gone.

    The replacement happens in the test body, because pytest's capture installs
    its own ``sys.stderr`` again when the test starts.
    """
    monkeypatch.setattr(sys, "stderr", broken_stream())
    monkeypatch.setenv(*_NAMED_JOURNAL_STREAM)


def test_an_unwritable_journal_does_not_fail_the_ranking(
    monkeypatch: pytest.MonkeyPatch, proc_root: Path
) -> None:
    """The diagnostic is best effort: a closed journal costs only the line."""
    _close_journal(monkeypatch)
    ranker = oom_rank.warning_ranker(proc_root=proc_root)

    assert ranker.rank(CHILD_PID, 800, group_id="g1") is False, (
        "a refused write is reported as unranked, never raised"
    )


def test_an_unwritable_journal_does_not_stop_a_placement(
    monkeypatch: pytest.MonkeyPatch, selector: selectors.BaseSelector, proc_root: Path
) -> None:
    """A refused score and a closed journal still launch and register the child."""
    groups, entry = _placed(selector, monkeypatch, _RecordingRanker())
    groups.oom_ranker = oom_rank.warning_ranker(proc_root=proc_root)
    _close_journal(monkeypatch)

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
