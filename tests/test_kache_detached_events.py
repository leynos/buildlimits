"""What an in-scope cache mode must never say, meter or do about a detached one.

A detached backend leaves work running in a server after its group's scope has
emptied, so the supervisor owes that work an accounting story: a start-up stop,
a drain token held until the server is verified empty, a recovery transaction
when the tokens starve, and operator guidance that names the service to
recover. kache and Trucker both run the compiler as a child of the wrapper
*inside* the group, so every one of those has nothing to act on. An event or a
sentence emitted anyway would not be a harmless extra: it would tell an
operator to go and recover a service this supervisor does not own.

Each test asks a wide aperture rather than one call -- a whole start-up
sequence, a whole group lifetime, a whole recovery tick -- because the failure
worth catching is a new detached-only path reaching an in-scope mode, not a
single function returning the wrong value. Every rule runs for both in-scope
backends, so a mode-specific shortcut cannot pass for a capability. Where a
test asserts that nothing happened, it also pins the reading that *would* have
made something happen in sccache mode, so a passing assertion cannot mean the
fixture was inert.

See ``docs/adrs/adr-0006-kache-cache-backend.md`` and
``docs/adrs/adr-0014-trucker-cache-backend.md``.
"""

import contextlib
import dataclasses as dc
import typing as typ
from pathlib import Path

import pytest
from cache_recovery_helpers import (
    MACHINE_STEP_SECONDS,
    CacheState,
    gauges,
    manager_for,
)
from request_helpers import crate_pending

from buildlimits import effect_dispatch, server_drain, status, status_render
from buildlimits.admission import Admission
from buildlimits.cache_recovery import CacheRecovery
from buildlimits.config import SupervisorConfig
from buildlimits.effects import Exit, Launch, ReturnToken
from buildlimits.metrics import Metrics
from buildlimits.recovery_barrier import RecoveryBarrier
from buildlimits.sccache import ManagedSccache
from buildlimits.server_watch import UNREACHABLE_POLLS_BEFORE_DIRECT, ServerWatch
from buildlimits.supervisor import Supervisor, SupervisorTelemetry
from buildlimits.timing import Clock

if typ.TYPE_CHECKING:
    from conftest import RecordingSink

    from buildlimits.cache_backend import CacheBackend, DetachedCacheBackend
    from buildlimits.metrics import MetricsPort

#: The backends whose accepted work never leaves the compiler group's scope.
IN_SCOPE_MODES = ("kache", "trucker")

IN_SCOPE = pytest.mark.parametrize("cache_mode", IN_SCOPE_MODES)


@dc.dataclass(slots=True)
class _InScopeServer:
    """An in-scope backend that refuses to be treated as a managed server.

    The two detached-only questions raise rather than answer. A supervisor for
    an in-scope cache that asks either of them has already broken the rule
    these tests state, and failing loudly names the caller; a scripted value
    would let it pass and be caught only as a mystery later.

    Attributes
    ----------
    reachable : bool
        The health reading :meth:`is_reachable` reports.
    server_queries : int
        How many detached-only questions were asked, which must stay zero.
    health_queries : int
        How many health polls were answered, so a test can tell a probe that
        ran and found nothing from one that never ran at all.
    """

    reachable: bool = True
    server_queries: int = 0
    health_queries: int = 0

    @property
    def in_scope_work(self) -> bool:
        """Every accepted compilation runs inside the group's own scope."""
        return True

    @property
    def may_start_unowned_daemon(self) -> bool:
        """Report that the guard has no subject in these scenarios."""
        return False

    def is_reachable(self) -> bool:
        """Report the scripted health reading, counting the poll."""
        self.health_queries += 1
        return self.reachable

    def drain_observation(self) -> typ.Never:
        """Raise: an in-scope cache has no detached work to read.

        Raises
        ------
        AssertionError
            Always, naming the detached-work probe a supervisor must never
            request.
        """
        self.server_queries += 1
        msg = "an in-scope cache asked for a detached drain reading"
        raise AssertionError(msg)

    def accounted_drain(self) -> int:
        """Raise: an in-scope cache has no server to account for.

        Raises
        ------
        AssertionError
            Always, because a token must never wait on work that cannot exist.
        """
        self.server_queries += 1
        msg = "an in-scope cache asked a server to account for its work"
        raise AssertionError(msg)


def _assert_not_metered(sink: RecordingSink, event: str, why: str) -> None:
    """Check a detached-only event was never emitted, for the stated reason."""
    assert sink.of_event(event) == [], f"{event} was metered although {why}"


def _watch(
    server: _InScopeServer,
    admission: Admission,
    metrics: MetricsPort,
    cache_mode: str,
) -> ServerWatch:
    """Watch an in-scope group's own scope through a backend with no server."""
    return ServerWatch(
        typ.cast("DetachedCacheBackend", server),
        admission,
        cache_mode,
        typ.cast("CacheBackend", server),
        metrics=metrics,
    )


def _machine(
    root: Path, cache_mode: str, metrics: MetricsPort, state: CacheState
) -> CacheRecovery:
    """Build a starved transaction with the strongest detached proof.

    In ``sccache`` mode the same reading opens a transaction on the first tick,
    which is what makes each in-scope assertion mean something.
    """
    return CacheRecovery(
        "starved",
        ManagedSccache("cache.service", root / "sccache.sock", manager_for(state)),
        root / "cache-recovery",
        counts=lambda: gauges(queued=1, server_drain=1),
        fault_kind=lambda: "live_work",
        zero_visible_roots=lambda: True,
        roots_are_visible=lambda: False,
        cache_mode=cache_mode,
        metrics=metrics,
    )


def _settings(cache_mode: str) -> SupervisorConfig:
    """Build a configuration that names no runnable client for the mode."""
    if cache_mode == "kache":
        return SupervisorConfig(
            cache_mode="kache",
            kache_executable="/nonexistent/kache",
            kache_socket=Path("/run/user/1/buildlimits/kache.sock"),
        )
    return SupervisorConfig(
        cache_mode="trucker",
        trucker_executable="/nonexistent/trucker",
        trucker_cache_home=Path("/nonexistent/cache"),
    )


@IN_SCOPE
def test_in_scope_start_up_never_stops_a_service_it_does_not_own(
    cache_mode: str, metrics: Metrics, metric_sink: RecordingSink, tmp_path: Path
) -> None:
    """The two start-up stops that account for a server both find nothing."""
    server = _InScopeServer()
    watch = _watch(
        server, Admission(cached=True, cache_detached=False), metrics, cache_mode
    )
    barrier = RecoveryBarrier(tmp_path / "cache-recovery")
    timing = Clock(now=lambda: 0.0, sleep=lambda _seconds: None)

    watch.quiesce_live_cache(barrier, timing)
    watch.drain_orphans()

    assert not barrier.path.exists(), "no barrier is written for a service nobody owns"
    assert server.server_queries == 0, "start-up asked no detached-only question"
    _assert_not_metered(
        metric_sink, "cache_quiesce", "no managed service was stopped at start-up"
    )


@IN_SCOPE
def test_an_emptied_in_scope_group_emits_no_server_drain_release(
    cache_mode: str, metrics: Metrics, metric_sink: RecordingSink
) -> None:
    """A group returns its token as it leaves, with no server to wait for.

    The leader is killed rather than finishing cleanly, which is the one case a
    detached backend treats as possibly leaving work behind. For an in-scope
    cache the ending cannot matter -- its compiler is a child of the group --
    so the token must come back regardless.
    """
    server = _InScopeServer()
    admission = Admission(cached=True, cache_detached=False)
    watch = _watch(server, admission, metrics, cache_mode)

    admission.submit(1, cacheable=True)
    [launch] = [
        effect for effect in admission.token_arrived(b"+") if isinstance(effect, Launch)
    ]
    admission.leader_exited(launch.group_id, Exit(signal=15))
    returned = [
        effect
        for effect in admission.group_emptied(launch.group_id)
        if isinstance(effect, ReturnToken)
    ]
    drained = server_drain.release_drained_tokens(watch)

    assert [effect.token for effect in returned] == [b"+"], (
        "the scenario is only meaningful if the emptied group gave its token back"
    )
    assert drained == [], "nothing was waiting on a server, so nothing is released"
    assert server.server_queries == 0, "the drain loop asked no detached-only question"
    _assert_not_metered(
        metric_sink, "server_drain_released", "no token waited on server accounting"
    )


@IN_SCOPE
def test_a_starved_in_scope_pool_never_opens_a_recovery(  # pylint: disable=too-many-arguments,too-many-positional-arguments  # pytest resolves one fixture per parameter.
    cache_mode: str,
    metrics: Metrics,
    metric_sink: RecordingSink,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Even the strongest detached proof opens nothing in an in-scope mode."""
    state = CacheState()
    root = tmp_path / cache_mode
    machine = _machine(root, cache_mode, metrics, state)
    for step in range(3):
        machine.tick(MACHINE_STEP_SECONDS * step)

    assert machine.describe(0.0)["phase"] == "idle", "no transaction ever opened"
    assert not (root / "cache-recovery").exists(), (
        "the barrier belongs to a service this mode does not own"
    )
    assert state.verbs == [], "the manager was never asked to stop or start"
    _assert_not_metered(metric_sink, "cache_recovery", "no recovery transaction opened")
    err = capsys.readouterr().err
    assert not err, f"an in-scope tick journaled guidance it cannot honour: {err!r}"

    control_state = CacheState()
    control = _machine(tmp_path / "control", "sccache", Metrics(), control_state)
    control.tick(0.0)
    assert control.describe(0.0)["phase"] == "quiescing", (
        "the reading is trigger-worthy, so the in-scope assertion is not vacuous"
    )


@IN_SCOPE
@pytest.mark.parametrize("caching", [True, False])
def test_status_names_the_in_scope_backend_and_no_managed_service(
    cache_mode: str,
    owned: contextlib.ExitStack,
    caching: bool,
) -> None:
    """Status describes an in-scope cache in its own words, in both states."""
    supervisor = Supervisor(_settings(cache_mode))
    owned.enter_context(contextlib.closing(supervisor))
    supervisor.admission.cached = caching

    document = status.describe(supervisor)
    text = status_render.render(document)

    phrase = (
        f"caching through {cache_mode}"
        if caching
        else f"{cache_mode} unavailable, compiling directly"
    )
    assert document["cache_mode"] == cache_mode, "the document names the mode it runs"
    assert phrase in text, text
    assert "sccache" not in text, (
        f"{cache_mode} status named the backend it is not using: {text!r}"
    )
    assert "build-limits-recover" not in text, (
        "an operator command that refuses in this mode must not be offered"
    )


@IN_SCOPE
@pytest.mark.parametrize(
    ("cached", "path"), [(True, "cached"), (False, "direct_fallback")]
)
def test_an_admitted_in_scope_request_names_its_backend(  # pylint: disable=too-many-arguments,too-many-positional-arguments  # pytest resolves one fixture per parameter.
    cache_mode: str,
    owned: contextlib.ExitStack,
    telemetry: tuple[Metrics, RecordingSink],
    cached: bool,
    path: str,
) -> None:
    """The metric says which cache served the build, not only how it went."""
    emitter, sink = telemetry
    supervisor = Supervisor(
        _settings(cache_mode), telemetry=SupervisorTelemetry(metrics=emitter)
    )
    owned.enter_context(contextlib.closing(supervisor))

    effect_dispatch.record_admitted(supervisor, crate_pending(1), cached=cached)

    [record] = sink.of_event("request_admitted")
    assert record["BUILD_LIMITS_CACHE_BACKEND"] == cache_mode, (
        "the backend is a field of its own, so cache_path keeps its meaning"
    )
    assert record["BUILD_LIMITS_CACHE_PATH"] == path, record


@IN_SCOPE
def test_an_in_scope_health_cycle_journals_only_its_own_lines(
    cache_mode: str, metrics: Metrics, capsys: pytest.CaptureFixture[str]
) -> None:
    """A composition change is worded for the backend and offers no command."""
    server = _InScopeServer(reachable=False)
    watch = _watch(
        server, Admission(cached=True, cache_detached=False), metrics, cache_mode
    )

    for _ in range(UNREACHABLE_POLLS_BEFORE_DIRECT):
        watch.refresh_cache_mode()
    server.reachable = True
    watch.refresh_cache_mode()

    err = capsys.readouterr().err
    assert server.health_queries == UNREACHABLE_POLLS_BEFORE_DIRECT + 1, (
        "both journal lines came from a real poll, not from a default reading"
    )
    assert f"{cache_mode} is unavailable; compiling directly" in err, err
    assert f"{cache_mode} is caching compilations" in err, err
    for absent in ("managed sccache", "build-limits-recover", "operator action"):
        assert absent not in err, (
            f"a {cache_mode} health change carried detached-only guidance: {err!r}"
        )
