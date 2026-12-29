"""The drain command acts only through its injected narrow ports.

Each test replaces one collaborator with a fake and proves the command's
observable effect travels through that seam: the ledger release, the metrics
events, the journal lines, the clock that bounds retries, the retained-age
reset and the pending-recovery outlook. No test constructs a ``ServerWatch``.
"""

import dataclasses as dc
import typing as typ

import pytest
from drain_fault_helpers import Journal

from buildlimits import drain_faults, drain_status, server_drain, server_release
from buildlimits.admission import Group, GroupState, ReturnToken
from buildlimits.admission_state import Counts
from buildlimits.cache_backend import DrainObservation, LiveCacheWorkError
from buildlimits.drain_guidance import PENDING_LIVE_WORK_ACTION
from buildlimits.drain_ports import DrainCommandPorts
from buildlimits.sccache import SccacheError

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission import Effect


@dc.dataclass(slots=True)
class FakeProbe:
    """A detached cache reading with an exact call count."""

    outcome: DrainObservation | Exception
    calls: int = 0

    def drain_observation(self) -> DrainObservation:
        """Return or raise the scripted reading."""
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


@dc.dataclass(slots=True)
class FakeLedger:
    """An admission ledger that records every command it receives."""

    held: dict[str, Group]
    releases: list[tuple[Group, ...]] = dc.field(default_factory=list)
    counts_calls: int = 0

    @property
    def groups(self) -> cabc.Mapping[str, Group]:
        """The live groups, by identifier."""
        return self.held

    def counts(self) -> Counts:
        """Snapshot the fake's gauges."""
        self.counts_calls += 1
        server_drain = sum(
            group.state is GroupState.SERVER_DRAIN for group in self.held.values()
        )
        return Counts(
            queued=0,
            held=len(self.held),
            running=0,
            draining=0,
            server_drain=server_drain,
            capacity=2,
            cached_moving=0,
        )

    def release_drained(self, groups: cabc.Sequence[Group]) -> list[Effect]:
        """Record the selection and return one token per selected group."""
        self.releases.append(tuple(groups))
        return [ReturnToken(group.token) for group in groups]


@dc.dataclass(slots=True)
class FakeMetrics:
    """A metrics port that keeps every event in order."""

    events: list[tuple[str, dict[str, object]]] = dc.field(default_factory=list)

    def emit(self, event: str, **fields: object) -> bool:
        """Keep one event and report that it was accepted."""
        self.events.append((event, fields))
        return True


@dc.dataclass(slots=True)
class FakeAge:
    """A retained-drain age that records only the command's resets."""

    resets: int = 0

    def reset(self) -> None:
        """Break the fake run."""
        self.resets += 1


@dc.dataclass(slots=True)
class FakeObserver:
    """An operation observer that records the command's probe call."""

    operations: list[str] = dc.field(default_factory=list)
    pending: list[bool] = dc.field(default_factory=list)

    def call[T](
        self,
        operation: str,
        action: cabc.Callable[[], T],
        *,
        pending: cabc.Callable[[T], bool] | None = None,
    ) -> T:
        """Record the operation, run the action and record its classification."""
        self.operations.append(operation)
        result = action()
        if pending is not None:
            self.pending.append(pending(result))
        return result


@dc.dataclass(slots=True)
class Fakes:
    """One test's fake collaborators, assembled into the production ports."""

    now: list[float]
    metrics: FakeMetrics = dc.field(default_factory=FakeMetrics)
    journal: Journal = dc.field(default_factory=Journal)
    age: FakeAge = dc.field(default_factory=FakeAge)
    observer: FakeObserver = dc.field(default_factory=FakeObserver)
    pending: list[bool] = dc.field(default_factory=lambda: [False])

    def ports(
        self,
        probe: FakeProbe,
        ledger: FakeLedger,
    ) -> DrainCommandPorts:
        """Bundle the fakes behind the production port shape."""
        return DrainCommandPorts(
            probe=probe,
            ledger=ledger,
            metrics=self.metrics,
            journal=self.journal,
            clock=lambda: self.now[0],
            settlement_clock=lambda: self.now[0],
            drain_age=self.age,
            observer=self.observer,
            automatic_recovery_pending=lambda: self.pending[0],
            cache_name="sccache",
        )


def _drained(group_id: str, token: bytes) -> Group:
    """Build one group waiting on the detached cache's work."""
    return Group(group_id, 1, token, True, state=GroupState.SERVER_DRAIN)


def _settled(ledger: FakeLedger, now: float) -> server_drain.DrainState:
    """Start a drain state in which every waiting group has already settled."""
    # These tests cover the seams; test_server_drain_settle covers the timing.
    began = now - server_release.RELEASE_SETTLE_SECONDS
    drained = [
        key
        for key, group in ledger.held.items()
        if group.state is GroupState.SERVER_DRAIN
    ]
    return server_drain.DrainState(settling_since=dict.fromkeys(drained, began))


def _release(
    fakes: Fakes,
    probe: FakeProbe,
    *,
    ledger: FakeLedger | None = None,
) -> list[Effect]:
    """Drive one command over the fakes, past the settle period, for its effects.

    Parameters
    ----------
    fakes : Fakes
        The test's configurable collaborators.
    probe : FakeProbe
        The cache reading the command consumes.
    ledger : FakeLedger | None
        The admission ledger; absent builds one token waiting on the server.

    Returns
    -------
    list[Effect]
        The command's effects.
    """
    if ledger is None:
        ledger = FakeLedger({"g1": _drained("g1", b"a")})
    return server_drain.release_drained_tokens(
        _settled(ledger, fakes.now[0]), fakes.ports(probe, ledger)
    )


def _release_one(
    *,
    active_compiles: int = 0,
) -> tuple[Fakes, FakeLedger, list[Effect]]:
    """Drive one release of a single waiting token through fresh fakes.

    Parameters
    ----------
    active_compiles : int
        Visible compiler trees the probe reports.

    Returns
    -------
    tuple[Fakes, FakeLedger, list[Effect]]
        The fakes, the ledger that saw the release and the command's effects.
    """
    fakes = Fakes(now=[0.0])
    ledger = FakeLedger({"g1": _drained("g1", b"a")})
    effects = _release(
        fakes,
        FakeProbe(DrainObservation(active_compiles, is_verified_empty=False)),
        ledger=ledger,
    )
    return fakes, ledger, effects


def test_the_command_releases_only_through_the_injected_ledger() -> None:
    """A successful reading reaches admission through the ledger port alone."""
    _, ledger, effects = _release_one()

    assert effects == [ReturnToken(b"a")], "the ledger's returns reach the caller"
    assert ledger.releases == [(ledger.held["g1"],)], (
        "the decision's selection is exact"
    )


def test_the_command_reads_the_cache_only_while_a_token_waits() -> None:
    """No waiting token means the probe port is never called."""
    ledger = FakeLedger({})
    probe = FakeProbe(DrainObservation(0, is_verified_empty=False))
    state = server_drain.DrainState()
    ports = Fakes(now=[0.0]).ports(probe, ledger)

    assert server_drain.release_drained_tokens(state, ports) == [], (
        "no waiting token means no release"
    )
    assert probe.calls == 0, "nothing waits, so nothing is read"

    ledger.held["g1"] = _drained("g1", b"a")
    server_drain.release_drained_tokens(state, ports)
    assert probe.calls == 1, "one poll reads the probe exactly once"


def test_the_command_observes_the_probe_only_through_the_observer() -> None:
    """The injected observer receives the fixed operation and pending answer."""
    fakes = Fakes(now=[0.0])
    probe = FakeProbe(DrainObservation(1, is_verified_empty=False))

    _release(fakes, probe)

    assert fakes.observer.operations == ["drain_probe"], "one fixed operation"
    assert fakes.observer.pending == [True], "visible work is pending"


def test_the_command_emits_metrics_only_through_the_injected_port() -> None:
    """The release record carries the injected ledger's gauges."""
    fakes, ledger, _ = _release_one()

    released = [
        fields
        for event, fields in fakes.metrics.events
        if event == "server_drain_released"
    ]
    assert len(released) == 1, "the release is emitted exactly once"
    gauges = released[0]
    assert gauges["released"] == 1, "one token's return is counted"
    assert ledger.counts_calls == 1, "one release reads the ledger gauges once"
    assert gauges["held"] == 0, "the prepared gauge accounts for the release"
    assert gauges["server_drain"] == 0, "released drains leave the gauge"
    assert gauges["capacity"] == 2, "the capacity is the ledger's"


def test_the_command_journals_only_through_the_injected_port(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The release line reaches the journal port and not standard error."""
    fakes, _, _ = _release_one()

    timing, attribution = fakes.journal.lines
    assert timing.endswith("settling=0 reason=settled"), "the wait ended"
    assert attribution == (
        "sccache attribution: 0 visible compiler root(s), 0 cached group(s) "
        "may own them; 1 drain token(s) may return"
    ), "the elapsed time accompanies the release wording"
    captured = capsys.readouterr()
    assert not captured.err, "the command never writes to stderr itself"


def test_the_command_bounds_retries_with_the_injected_clock() -> None:
    """A probe fault backs off for the injected clock's thirty seconds."""
    fakes = Fakes(now=[0.0])
    probe = FakeProbe(SccacheError("injected transport refusal"))
    state = server_drain.DrainState()
    ports = fakes.ports(probe, FakeLedger({"g1": _drained("g1", b"a")}))

    for _ in range(drain_faults.DRAIN_FAILURE_LIMIT):
        assert server_drain.release_drained_tokens(state, ports) == [], (
            "a probe fault releases nothing"
        )
    assert state.attempts == drain_faults.DRAIN_FAILURE_LIMIT, (
        "every failure spends an attempt"
    )
    assert state.next_poll == pytest.approx(drain_faults.DRAIN_RETRY_SECONDS), (
        "the injected clock sets the backoff"
    )
    assert probe.calls == drain_faults.DRAIN_FAILURE_LIMIT, "each attempt reads once"
    assert fakes.journal.lines[-1].startswith("drain requires operator action: "), (
        "the exhausted budget installs mandatory guidance"
    )

    fakes.now[0] = drain_faults.DRAIN_RETRY_SECONDS - 0.1
    server_drain.release_drained_tokens(state, ports)
    assert probe.calls == drain_faults.DRAIN_FAILURE_LIMIT, "the backoff holds"

    fakes.now[0] = drain_faults.DRAIN_RETRY_SECONDS
    server_drain.release_drained_tokens(state, ports)
    assert probe.calls == drain_faults.DRAIN_FAILURE_LIMIT + 1, "the clock advances"


def test_a_partial_release_breaks_the_age_only_through_the_injected_port() -> None:
    """A release that leaves a token held restarts the retained-drain age."""
    fakes = Fakes(now=[0.0])
    ledger = FakeLedger({"g1": _drained("g1", b"a"), "g2": _drained("g2", b"b")})

    effects = _release(
        fakes,
        FakeProbe(DrainObservation(1, is_verified_empty=False)),
        ledger=ledger,
    )

    assert len(effects) == 1, "one visible root leaves one token held"
    assert fakes.age.resets == 1, "the remaining groups start a fresh stale proof"


def test_a_retained_reading_leaves_the_age_alone() -> None:
    """A reading that releases nothing does not restart the retained age."""
    fakes, _, effects = _release_one(active_compiles=1)

    assert effects == [], "a visible root releases nothing"
    assert fakes.age.resets == 0, "the retained age is not broken"


def test_a_complete_release_breaks_the_age_only_through_the_injected_port() -> None:
    """An emptied retained set also starts its next proof from now."""
    fakes = Fakes(now=[0.0])

    _release(fakes, FakeProbe(DrainObservation(0, is_verified_empty=False)))

    assert fakes.age.resets == 1, "a later drain cannot inherit the released age"


def test_the_command_reads_pending_recovery_only_through_the_callable() -> None:
    """The fallback wording follows the injected recovery outlook."""
    fakes = Fakes(now=[0.0], pending=[True])
    state = server_drain.DrainState()
    ports = fakes.ports(
        FakeProbe(LiveCacheWorkError("visible compiler roots=0", roots=0)),
        FakeLedger({"g1": _drained("g1", b"a")}),
    )

    for _ in range(drain_faults.DRAIN_FAILURE_LIMIT):
        server_drain.release_drained_tokens(state, ports)

    assert fakes.journal.lines[-1] == (
        "drain recovery is pending automatically; operator action is only a "
        f"fallback: {PENDING_LIVE_WORK_ACTION}"
    ), "the pending outlook selects the fallback wording"


def test_status_predicates_answer_from_the_injected_state() -> None:
    """The status seam reads a DrainState and nothing else."""
    state = server_drain.DrainState(
        kind="live_work",
        action_kind="live_work",
        fault_roots=0,
    )

    assert drain_status.zero_visible_roots(state) is True, (
        "an established zero proves it"
    )
    assert drain_status.roots_are_visible(state) is False, "zero roots are not visible"
    assert drain_status.recovery_action(state, is_pending=lambda: True) == (
        PENDING_LIVE_WORK_ACTION
    ), "a pending recovery selects the fallback wording"
    assert "build-limits-recover" in (
        drain_status.recovery_action(state, is_pending=lambda: False) or ""
    ), "no pending recovery names the operator command"
    assert drain_status.recovery_action_is_fallback(state, is_pending=lambda: True), (
        "a pending live-work recovery is a fallback"
    )
