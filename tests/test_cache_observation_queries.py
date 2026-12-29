"""Read containment without consuming the next poll's state or report.

Unknown membership remains explicit in status while the legacy process list
retains its wire type. Only refresh records observations and journals changes.
"""

import collections.abc as cabc
import contextlib
import dataclasses as dc
from pathlib import Path
from unittest import mock

import pytest
from kache_guard_helpers import (
    cache_processes,
    fake_scope,
    journalled_lines,
    observed_stray,
)

from buildlimits import (
    cache_guard,
    kache_guard,
    kache_observation,
    status,
    status_render,
)
from buildlimits.cache_backend import CacheError
from buildlimits.config import SupervisorConfig
from buildlimits.supervisor import Supervisor

__all__ = ["cache_processes"]


@contextlib.contextmanager
def _observing(
    strays: kache_guard.Strays, directory: Path
) -> cabc.Generator[Supervisor]:
    """Bind one observer for these status query isolation tests.

    Yields
    ------
    Supervisor
        A supervisor whose observer resolves the supplied scope directory.
    """
    with contextlib.closing(
        Supervisor(SupervisorConfig(cache_mode="kache"))
    ) as supervisor:
        supervisor.groups.slice_dir = directory
        supervisor.groups.guard = kache_guard.bind_observer(
            strays,
            lambda ids: [supervisor.groups.running[key].scope_dir for key in ids],
            lambda: supervisor.groups.slice_dir,
        )
        yield supervisor


def test_status_does_not_change_observer_or_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cache_processes: set[int]
) -> None:
    """The read path cannot consume an unseen stray or its warning."""
    strays, lines = observed_stray(monkeypatch, tmp_path, cache_processes)
    with _observing(strays, tmp_path) as supervisor:
        before = dc.asdict(strays)
        reading = status.describe(supervisor)
        assert reading["stray_kache_processes"] == [4242], "report observed membership"
        assert dc.asdict(strays) == before, "queries leave state unchanged"
        assert not lines, "queries never journal"
        strays.refresh(tmp_path, [])
        assert strays.pids == (4242,), "refresh stores the observation"
        assert len(lines) == 1, "refresh reports the change once"


def test_unreadable_slice_remains_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed read cannot certify that no uncovered work exists."""
    (tmp_path / "cgroup.procs").write_text("42\n")
    original_reader = kache_observation._members
    failure = PermissionError("membership unavailable")
    monkeypatch.setattr(kache_observation, "_members", mock.Mock(side_effect=failure))
    strays = kache_guard.Strays((42,), (42,))
    with pytest.raises(CacheError):
        strays.observe(tmp_path, [])
    assert strays.pids == (42,) and strays._journaled == (42,), (
        "initialize both baselines"
    )
    lines = journalled_lines(monkeypatch)
    strays.refresh(tmp_path, [])
    strays.refresh(tmp_path, [])
    assert len(lines) == 1, "poll failures are reported once while unavailable"
    assert strays.pids == (42,) and strays._journaled == (42,), (
        "failed refresh keeps both baselines"
    )
    with _observing(strays, tmp_path) as supervisor:
        reading = status.describe(supervisor)
        assert reading["stray_kache_processes"] == [], "retain the list wire type"
        assert reading["stray_kache_observation_complete"] is False, (
            "unavailable readings are incomplete"
        )
        assert reading["stray_kache_observation_source"] == "unavailable", (
            "report the observation source"
        )
        assert "observation unknown" in status_render.render(reading), (
            "do not present an unreadable scope as empty"
        )
    monkeypatch.setattr(kache_observation, "_members", original_reader)
    (tmp_path / "cgroup.procs").write_text("")
    strays.refresh(tmp_path, [])
    assert not strays.pids and not strays._journaled, (
        "clear both baselines after recovery"
    )
    assert len(lines) == 2, "successful refresh records the clearing"


def test_missing_control_is_an_explicit_operation(tmp_path: Path) -> None:
    """The fallible control lookup remains a named method."""
    from cache_recovery_machines import machine_for

    machine, _ = machine_for(tmp_path)
    machine.cache = None
    with pytest.raises(CacheError, match="no detached cache"):
        machine.require_control()


def test_unreadable_process_identity_is_unknown() -> None:
    """Permission failures cannot certify absence of an uncovered process."""
    with mock.patch.object(Path, "readlink", side_effect=PermissionError("denied")):
        with pytest.raises(CacheError, match="cannot identify cache process"):
            kache_observation.is_cache_process(42, {"kache"})
    with mock.patch.object(Path, "readlink", side_effect=FileNotFoundError):
        assert not kache_observation.is_cache_process(42, {"kache"}), (
            "a vanished PID is absent"
        )


def test_membership_file_failure_is_not_empty(tmp_path: Path) -> None:
    """The strict scan propagates a read error instead of skipping its scope."""
    (tmp_path / "cgroup.procs").touch()
    with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
        with pytest.raises(CacheError, match="cannot read cache containment"):
            kache_observation.membership(tmp_path, [])


def test_observation_order_does_not_repeat_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cache_processes: set[int]
) -> None:
    """Traversal order alone cannot change membership or journal a new stray."""
    strays, lines = observed_stray(monkeypatch, tmp_path, cache_processes)
    extra = fake_scope(tmp_path, "a-first", [4243])
    cache_processes.add(4243)
    scopes = [tmp_path / "buildlimits-forgotten.scope", extra]
    rows = [(tmp_path, [], ["cgroup.procs"])] + [
        (scope, [], ["cgroup.procs"]) for scope in scopes
    ]
    with mock.patch.object(
        Path, "walk", side_effect=[iter(rows), iter(reversed(rows))]
    ):
        strays.refresh(tmp_path, [])
        first = strays.pids
        strays.refresh(tmp_path, [])
    assert first == (4243, 4242), "membership follows sorted scope paths"
    assert strays.pids == first, "traversal order cannot change the observation"
    assert len(lines) == 1, "an unchanged observation is journalled once"


@pytest.mark.parametrize("descendant", [False, True])
def test_existing_directory_without_membership_is_unknown(
    tmp_path: Path, descendant: bool
) -> None:
    """An incomplete scope cannot certify absence of uncovered processes."""
    if descendant:
        (tmp_path / "cgroup.procs").touch()
        (tmp_path / "child.scope").mkdir()
    with pytest.raises(CacheError, match="cannot read cache containment"):
        kache_guard.Strays.observe(tmp_path, [])


def test_alternate_observer_failure_has_neutral_provenance() -> None:
    """Unavailable alternate evidence never claims to be a kache observation."""
    with contextlib.closing(Supervisor(SupervisorConfig())) as supervisor:
        supervisor.groups.guard = cache_guard.ContainmentObserver(
            mock.Mock(side_effect=CacheError("unavailable")), mock.Mock()
        )
        reading = status.describe(supervisor)
    assert reading["stray_cache_processes"] == [], "retain the alternate wire type"
    assert reading["stray_cache_observation_complete"] is False, (
        "alternate membership is explicitly unknown"
    )
    assert reading["stray_cache_observation_source"] == "unavailable", (
        "preserve failure provenance"
    )
    assert "stray_kache_observation_complete" not in reading, (
        "only kache owns kache provenance"
    )
    rendered = status_render.render(reading)
    assert "stray cache process observation unknown" in rendered, (
        "human output must preserve unavailable alternate evidence"
    )
    assert "stray kache" not in rendered, "alternate observers retain their identity"


def test_unavailable_kache_reading_renders_unknown() -> None:
    """A saved kache document with no processes still exposes unavailable evidence."""
    rendered = status_render.render({
        "stray_kache_processes": [],
        "stray_kache_observation_source": "unavailable",
        "stray_kache_observation_complete": False,
    })
    assert "stray cache process observation unknown" in rendered, (
        "the established kache diagnostic remains visible independently"
    )
