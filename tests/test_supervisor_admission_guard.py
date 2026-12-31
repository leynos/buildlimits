"""The stray-process guard's admission-time reading.

:mod:`test_kache_guard` covers the reading itself: what it finds, what counts
as covered and when a change is journalled. :mod:`test_supervisor_effects`
covers the launch handler's ordering. This module is the seam between the two
-- a launch taking the reading at all -- and sits on its own so both stay
within the repository's module-size ceiling.
"""

import typing as typ
from pathlib import Path

import pytest
from groups_helpers import FakeGroups
from kache_guard_helpers import journalled_lines
from pool_helpers import attach_pool
from request_helpers import crate_pending
from supervisor_helpers import supervisor

from buildlimits import kache_guard
from buildlimits.admission import Group, GroupState
from buildlimits.cache_backend import DirectCache
from buildlimits.config import SupervisorConfig
from buildlimits.kache import Kache

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.groups import Groups
    from buildlimits.supervisor import Supervisor

__all__ = ["supervisor"]  # Re-exported so pytest finds the fixture here.


def test_admission_reads_the_slice_for_strays_before_placing_the_group(
    supervisor: Supervisor,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The guard runs at admission, so a leaked daemon is reported promptly.

    The guard's only other refresh is the five-second cache poll, so a group
    admitted straight after a leak could compose against a cache whose daemon
    is no longer accounted for without anything saying so. Reading the slice
    before placement also means the reading describes the state the group is
    admitted into, not one that already includes its own processes.
    """
    slice_dir = tmp_path / "buildlimits-compilers.slice"
    slice_dir.mkdir()
    stale = slice_dir / "buildlimits-old.scope"
    stale.mkdir()
    (stale / "cgroup.procs").write_text("4242\n", encoding="ascii")
    monkeypatch.setattr(kache_guard, "_is_kache", lambda pid: pid == 4242)
    lines = journalled_lines(monkeypatch)

    groups = FakeGroups(
        order=[],
        placed=None,
        settings=SupervisorConfig(cache_mode="kache", kache_socket=Path("/d.sock")),
        backend=Kache("/managed/kache"),
        slice_dir=slice_dir,
    )
    supervisor.groups = typ.cast("Groups", groups)
    supervisor.admission.groups["g1"] = Group(
        "g1", request_id=1, token=b"a", cached=True, state=GroupState.RUNNING
    )
    supervisor.requests.pending[1] = crate_pending(1)
    attach_pool(supervisor)

    supervisor._launch(1, "g1", cached=True)

    assert groups.guard.pids == (4242,), (
        "the launch itself took the reading; the poll never had to run"
    )
    assert len(lines) == 1, f"the reading reaches the journal: {lines}"
    assert "4242" in lines[0], lines[0]


@pytest.mark.parametrize(
    "case",
    [(None, False), ("direct", False), ("sccache", False), ("kache", True)],
    ids=["default-no-cache", "direct", "detached-cache", "in-scope-cache"],
)
def test_admission_guard_reads_only_for_an_in_scope_cache(
    supervisor: Supervisor,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: tuple[str | None, bool],
) -> None:
    """The composed launch skips both guard operations when no cache needs them."""
    cache_mode, should_read = case
    settings = (
        SupervisorConfig()
        if cache_mode is None
        else SupervisorConfig(cache_mode=cache_mode)
    )
    if cache_mode == "kache":
        settings = SupervisorConfig(cache_mode="kache", kache_socket=Path("/d.sock"))
    groups = FakeGroups(order=[], placed=None, settings=settings, slice_dir=tmp_path)
    groups.on_place = lambda: groups.order.append("place")
    match settings.cache_mode:
        case "kache":
            groups.backend = Kache("/managed/kache")
        case "direct":
            groups.backend = DirectCache()
    supervisor.groups = typ.cast("Groups", groups)
    supervisor.settings = settings
    cached = settings.cache_mode != "direct"
    supervisor.admission.groups["g1"] = Group(
        "g1", request_id=1, token=b"a", cached=cached, state=GroupState.RUNNING
    )
    supervisor.requests.pending[1] = crate_pending(1)
    attach_pool(supervisor)
    refresh = kache_guard.Strays.refresh
    observe = kache_guard.Strays.observe

    def refresh_spy(
        guard: kache_guard.Strays, slice_dir: Path | None, admitted: cabc.Iterable[Path]
    ) -> None:
        """Observe the real refresh entry while retaining its normal behaviour."""
        groups.order.append("refresh")
        refresh(guard, slice_dir, admitted)

    def observe_spy(
        guard: kache_guard.Strays, slice_dir: Path | None, admitted: cabc.Iterable[Path]
    ) -> tuple[int, ...]:
        """Observe the real reading before its result reaches placement."""
        groups.order.append("observe")
        return observe(guard, slice_dir, admitted)

    monkeypatch.setattr(kache_guard.Strays, "refresh", refresh_spy)
    monkeypatch.setattr(kache_guard.Strays, "observe", observe_spy)
    supervisor._launch(1, "g1", cached=cached)
    assert groups.order == (
        ["refresh", "observe", "place"] if should_read else ["place"]
    ), "only an in-scope cache reads the guard before placement"
