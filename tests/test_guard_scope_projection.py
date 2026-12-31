"""Check held-scope coverage through cache polling and status observations."""

import collections.abc as cabc
from pathlib import Path
from unittest import mock

import pytest

from buildlimits import kache_guard, status, supervisor_polling
from buildlimits.config import SupervisorConfig
from buildlimits.group_scope import Running
from buildlimits.supervisor import Supervisor


@pytest.fixture
def guarded_supervisor() -> cabc.Generator[Supervisor]:
    """Own a cache supervisor whose scope order differs from its name order."""
    supervisor = Supervisor(
        SupervisorConfig(cache_mode="kache", kache_socket=Path("/run/kache.sock"))
    )
    supervisor.groups.running.update({
        "two": Running("two", 2, Path("/slice/two.scope"), mock.Mock()),
        "one": Running("one", 1, Path("/slice/one.scope"), mock.Mock()),
    })
    supervisor.groups.slice_dir = Path("/slice")
    try:
        yield supervisor
    finally:
        supervisor.selector.close()


@pytest.mark.parametrize("route", ["poll", "status"])
def test_guard_observes_current_held_scopes_in_registry_order(
    guarded_supervisor: Supervisor,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    """Both observations cover every held scope, then forget a removed owner."""
    supervisor = guarded_supervisor
    readings: list[tuple[Path | None, list[Path]]] = []

    def observe(
        _guard: kache_guard.Strays,
        slice_dir: Path | None,
        admitted: cabc.Iterable[Path],
    ) -> tuple[int, ...]:
        """Capture the production call site's scope projection."""
        readings.append((slice_dir, list(admitted)))
        return ()

    monkeypatch.setattr(kache_guard.Strays, "observe", observe)
    monkeypatch.setattr(type(supervisor.server), "refresh_cache_mode", lambda _: None)
    supervisor._next_cache_poll = 0.0

    def read(now: float) -> None:
        """Invoke the selected production observation after its poll deadline."""
        if route == "poll":
            supervisor_polling._poll_cache(supervisor, now)
        else:
            assert not status._stray_kache_processes(supervisor), "no stray processes"

    read(1.0)
    assert readings == [
        (Path("/slice"), [Path("/slice/two.scope"), Path("/slice/one.scope")])
    ], "all held scopes reach the guard in registry order"
    del supervisor.groups.running["two"]
    read(1.0 + supervisor_polling.CACHE_POLL_SECONDS)
    assert readings[-1] == (Path("/slice"), [Path("/slice/one.scope")]), (
        "a removed owner cannot cover work in the next reading"
    )
