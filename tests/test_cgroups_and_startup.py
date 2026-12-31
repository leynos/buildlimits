"""Tests for control-group helpers and supervisor start-up."""

import errno
import itertools
import os
import signal
import tempfile
from pathlib import Path, PurePosixPath

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from buildlimits import cgroups, startup
from buildlimits.timing import Clock

SLICE = "buildlimits-compilers.slice"
_names = st.text(st.characters(categories=["L", "N"]), min_size=1, max_size=8)
_event_text = st.text(
    st.characters(min_codepoint=32, max_codepoint=126, blacklist_characters="\r\n"),
    max_size=24,
)
_event_noise = st.lists(
    st.one_of(
        st.sampled_from(["frozen 0", "memory.current 0"]),
        _event_text.map(lambda text: f"other:{text}"),
    ),
    max_size=5,
)
_event_whitespace = st.sampled_from(["", " ", "  ", "\t", " \t"])
_event_separator = st.sampled_from([" ", "  ", "\t", " \t", "\t "])


@given(st.lists(_names, max_size=5))
def test_unified_paths_round_trip(parts: list[str]) -> None:
    """A unified-hierarchy line yields its path; others are ignored."""
    path = "/" + "/".join(parts)
    text = f"1:name=systemd:/legacy\n0::{path}\n"
    assert cgroups.parse_unified_path(text) == PurePosixPath(path), (
        "the unified-hierarchy line's path round-trips"
    )


@given(st.lists(_names, max_size=4), _names)
def test_only_scopes_directly_under_the_slice_count(
    prefix: list[str], name: str
) -> None:
    """A scope counts only when its parent is the compilers slice."""
    scope = f"{cgroups.SCOPE_PREFIX}{name}{cgroups.SCOPE_SUFFIX}"
    base = PurePosixPath("/", *prefix)
    assert cgroups.is_admitted_scope(base / SLICE / scope, SLICE), (
        "a scope directly under the slice is admitted"
    )
    assert cgroups.is_admitted_scope(base / SLICE / scope / "child", SLICE), (
        "a descendant of an admitted scope is admitted"
    )
    assert not cgroups.is_admitted_scope(base / scope, SLICE), (
        "a scope outside the slice is not admitted"
    )
    assert not cgroups.is_admitted_scope(base / SLICE / f"{name}.scope", SLICE), (
        "a scope missing the compiler prefix is not admitted"
    )


def _fake_group(root: Path, name: str, *, populated: bool, pids: list[int]) -> Path:
    """Create a directory that looks like a control group."""
    group = root / name
    group.mkdir(parents=True)
    (group / "cgroup.events").write_text(f"populated {int(populated)}\nfrozen 0\n")
    (group / "cgroup.procs").write_text("".join(f"{pid}\n" for pid in pids))
    return group


def test_population_and_members_are_read(tmp_path: Path) -> None:
    """Population comes from cgroup.events; members from every cgroup.procs."""
    group = _fake_group(tmp_path, "a.scope", populated=True, pids=[10])
    _fake_group(group, "sub", populated=True, pids=[11, 12])
    assert cgroups.is_populated(group), "the group with a member is populated"
    assert sorted(cgroups.member_pids(group)) == [
        10,
        11,
        12,
    ], "members come from every nested cgroup.procs"
    assert not cgroups.is_populated(tmp_path / "gone.scope"), (
        "an absent group is not populated"
    )
    assert not cgroups.member_pids(tmp_path / "gone.scope"), (
        "an absent group has no members"
    )


def test_an_unreadable_group_is_not_taken_for_empty(tmp_path: Path) -> None:
    """Only a removed group reads as empty; any other read failure is raised."""
    group = tmp_path / "a.scope"
    # A directory where cgroup.events belongs fails to read with EISDIR.
    (group / "cgroup.events").mkdir(parents=True)
    with pytest.raises(IsADirectoryError):
        cgroups.is_populated(group)


def test_an_unreadable_member_list_is_not_taken_for_empty(tmp_path: Path) -> None:
    """A member list that cannot be read is raised, not counted as no members."""
    group = _fake_group(tmp_path, "a.scope", populated=True, pids=[10])
    nested = group / "sub"
    nested.mkdir()
    # A self-referencing link fails to read with ELOOP, even for root.
    (nested / "cgroup.procs").symlink_to("cgroup.procs")
    with pytest.raises(OSError, match="symbolic links"):
        cgroups.member_pids(group)


def test_forced_termination_writes_cgroup_kill(tmp_path: Path) -> None:
    """SIGKILL goes through cgroup.kill; an absent group is ignored."""
    group = _fake_group(tmp_path, "a.scope", populated=True, pids=[])
    cgroups.terminate(group, force=True)
    assert (group / "cgroup.kill").read_text() == "1", (
        "forced termination writes cgroup.kill"
    )
    cgroups.terminate(tmp_path / "gone.scope", force=True)


def test_forced_termination_kills_members_without_cgroup_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kernel without cgroup.kill still has every member killed."""
    group = _fake_group(tmp_path, "a.scope", populated=True, pids=[10, 11])
    # A directory in its place makes the write fail as an absent file would.
    (group / "cgroup.kill").mkdir()
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(
        cgroups.os, "kill", lambda pid, number: sent.append((pid, number))
    )
    cgroups.terminate(group, force=True)
    assert sent == [(10, signal.SIGKILL), (11, signal.SIGKILL)], (
        "each member is sent SIGKILL directly"
    )


def test_membership_waits_until_the_process_moves(tmp_path: Path) -> None:
    """The barrier opens only once /proc shows the new scope."""
    clock = itertools.count(0.0, 0.5)
    own = cgroups.own_path()
    assert own is not None, "the test process is on the unified hierarchy"
    assert cgroups.wait_for_membership(
        os.getpid(),
        own.name,
        1.0,
        clock=Clock(now=lambda: next(clock), sleep=lambda _s: None),
    ), "the barrier opens once the process shows in its own scope"
    clock = itertools.count(0.0, 0.5)
    assert not cgroups.wait_for_membership(
        os.getpid(),
        "never.scope",
        1.0,
        clock=Clock(now=lambda: next(clock), sleep=lambda _s: None),
    ), "the barrier never opens for a scope the process never joins"


def test_child_scopes_lists_only_supervisor_scopes(tmp_path: Path) -> None:
    """Start-up drains supervisor scopes only."""
    _fake_group(tmp_path, "buildlimits-1-g1.scope", populated=False, pids=[])
    _fake_group(tmp_path, "other.scope", populated=False, pids=[])
    assert [p.name for p in cgroups.child_scopes(tmp_path)] == [
        "buildlimits-1-g1.scope"
    ], "only supervisor scopes are listed"
    assert cgroups.child_scopes(tmp_path / "absent.slice") == [], (
        "an absent slice has no child scopes"
    )


@pytest.mark.parametrize(
    ("unit", "expected"),
    [
        ("buildlimits.slice", "buildlimits.slice"),
        (
            "buildlimits-compilers.slice",
            "buildlimits.slice/buildlimits-compilers.slice",
        ),
        ("a-b-c.slice", "a.slice/a-b.slice/a-b-c.slice"),
    ],
)
def test_slice_paths_follow_dash_nesting(unit: str, expected: str) -> None:
    """Slice names nest at each dash, as systemd does."""
    assert startup.slice_path(PurePosixPath("/u"), unit) == PurePosixPath(
        "/u", expected
    ), "slice names nest at each dash"


def test_the_supervisor_must_run_under_a_user_manager() -> None:
    """Outside user@.service there is no subtree to create scopes in."""
    with pytest.raises(startup.StartupError, match="user service"):
        startup.user_manager_root(PurePosixPath("/init.scope"))


def test_drain_kills_survivors_and_waits(tmp_path: Path) -> None:
    """Surviving scopes are killed; start-up proceeds once they empty."""
    scope = _fake_group(tmp_path, "buildlimits-9-g1.scope", populated=True, pids=[])
    checks = iter([True, False])

    def empties(_seconds: float) -> None:
        """Simulate the scope emptying after the first sleep call."""
        if not next(checks):
            (scope / "cgroup.events").write_text("populated 0\n")

    assert startup.drain_slice(tmp_path, 5.0, Clock(sleep=empties)) == 1, (
        "the surviving scope is killed"
    )
    assert (scope / "cgroup.kill").read_text() == "1", (
        "start-up proceeds once the scope empties"
    )


def test_drain_refuses_to_start_past_the_timeout(tmp_path: Path) -> None:
    """A scope that will not drain prevents start-up."""
    _fake_group(tmp_path, "buildlimits-9-g1.scope", populated=True, pids=[])
    clock = itertools.count(0.0, 1.0)
    with pytest.raises(startup.StartupError, match="did not drain"):
        startup.drain_slice(
            tmp_path, 2.0, Clock(now=lambda: next(clock), sleep=lambda _s: None)
        )


def test_the_singleton_lock_excludes_a_second_supervisor(tmp_path: Path) -> None:
    """A second supervisor cannot take the lock."""
    lock = tmp_path / "run" / "supervisor.lock"
    held = startup.acquire_lock(lock)
    try:
        assert oct(lock.parent.stat().st_mode & 0o777) == oct(0o700), (
            "the lock directory is private to its owner"
        )
        pid = os.fork()
        if pid == 0:  # pragma: no cover - child
            try:
                startup.acquire_lock(lock)
            except startup.StartupError:
                os._exit(0)
            os._exit(1)
        _pid, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0, (
            "the second supervisor's lock attempt is refused"
        )
    finally:
        os.close(held)


@pytest.mark.parametrize(
    "events",
    [
        None,
        "",
        "frozen 0\n",
        "populated 2\n",
        "populated x\n",
        "populated 0\npopulated 1\n",
    ],
)
def test_unknown_population_never_proves_emptiness(
    tmp_path: Path, events: str | None
) -> None:
    """Only a removed scope or one explicit population value proves state."""
    group = tmp_path / "scope"
    group.mkdir()
    if events is not None:
        (group / "cgroup.events").write_text(events)
    with pytest.raises(OSError, match=r"No such file|population"):
        cgroups.is_populated(group)


@example(observation=("1", ["frozen 0"], "", " ", ""))
@given(
    observation=st.tuples(
        st.sampled_from(["0", "1"]),
        _event_noise,
        _event_whitespace,
        _event_separator,
        _event_whitespace,
    )
)
def test_population_observation_ignores_other_events_and_whitespace(
    observation: tuple[str, list[str], str, str, str],
) -> None:
    """One recognized population value remains authoritative among other events."""
    population, other_events, leading_whitespace, separator, trailing_whitespace = (
        observation
    )
    with tempfile.TemporaryDirectory() as temporary_directory:
        group = Path(temporary_directory) / "scope"
        group.mkdir()
        population_line = (
            f"{leading_whitespace}populated{separator}{population}{trailing_whitespace}"
        )
        (group / "cgroup.events").write_text(
            "\n".join([*other_events, population_line]), encoding="ascii"
        )

        assert cgroups.is_populated(group) is (population == "1"), (
            "one exact population value determines the result among other events"
        )


@given(
    other_events=_event_noise,
    population_observation=st.one_of(
        st.none(),
        st.sampled_from([
            "populated",
            "populated 2",
            "populated x",
            "populated 01",
            "populated 0 extra",
            "populated\t1 extra",
        ]),
        st.tuples(
            st.sampled_from(["0", "1"]),
            st.text(
                st.characters(min_codepoint=33, max_codepoint=126),
                min_size=1,
                max_size=8,
            ),
        ).map(lambda parts: f"populated\t{parts[0]} {parts[1]}"),
    ),
)
def test_malformed_population_observations_raise_eio(
    other_events: list[str], population_observation: str | None
) -> None:
    """Missing or malformed population evidence cannot prove emptiness."""
    with tempfile.TemporaryDirectory() as temporary_directory:
        group = Path(temporary_directory) / "scope"
        group.mkdir()
        events = [*other_events]
        if population_observation is not None:
            events.append(population_observation)
        (group / "cgroup.events").write_text("\n".join(events), encoding="ascii")

        with pytest.raises(
            OSError, match="invalid cgroup population observation"
        ) as error:
            cgroups.is_populated(group)

        assert error.value.errno == errno.EIO, "unknown population evidence raises EIO"


@given(
    other_events=_event_noise,
    first_population=st.sampled_from(["0", "1"]),
    second_population=st.sampled_from(["0", "1"]),
    separator=_event_separator,
)
def test_duplicate_population_observations_raise_eio(
    other_events: list[str],
    first_population: str,
    second_population: str,
    separator: str,
) -> None:
    """Even matching duplicate population values are ambiguous evidence."""
    with tempfile.TemporaryDirectory() as temporary_directory:
        group = Path(temporary_directory) / "scope"
        group.mkdir()
        population_lines = [
            f"populated {first_population}",
            f"populated{separator}{second_population}",
        ]
        (group / "cgroup.events").write_text(
            "\n".join([*other_events, *population_lines]), encoding="ascii"
        )

        with pytest.raises(
            OSError, match="invalid cgroup population observation"
        ) as error:
            cgroups.is_populated(group)

        assert error.value.errno == errno.EIO, (
            "duplicate population evidence raises EIO"
        )


def test_detached_events_require_confirmed_scope_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An open events file can outlive the kernel scope it describes."""
    group = tmp_path / "ending.scope"
    group.mkdir()

    def detached(path: Path, **_kwargs: str) -> str:
        """Model an events descriptor detached during a read."""
        assert path == group / "cgroup.events", "read the selected scope"
        raise OSError(errno.ENODEV, "detached events")

    monkeypatch.setattr(Path, "read_text", detached)
    with pytest.raises(OSError, match="detached events") as exc:
        cgroups.is_populated(group)
    assert exc.value.errno == errno.ENODEV, "a surviving scope is unverified"
    group.rmdir()
    assert not cgroups.is_populated(group), "the scope was removed during the read"
