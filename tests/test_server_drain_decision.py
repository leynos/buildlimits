"""The drain poll reads a decision before any command applies it.

It verifies the pure server_drain decision against scripted readings and
interval evidence before any command changes ownership.
"""

import typing as typ

import pytest
from test_server_watch import FakeServer, _draining, _watch

from buildlimits import server_drain
from buildlimits.admission import Admission, GroupState
from buildlimits.sccache import SccacheError

if typ.TYPE_CHECKING:
    from buildlimits.server_watch import ServerWatch


def _decide(
    watch: ServerWatch, since: dict[str, float] | None = None
) -> server_drain.DrainDecision:
    """Read one decision from a watch at second 10 without applying it."""
    return server_drain.drain_decision(
        watch.server.drain_observation,
        list(watch.admission.groups.values()),
        since=since or {},
        clock=lambda: 10.0,
    )


class _NoMetrics:
    """Fail if a decision path emits a metric."""

    def emit(self, *_args: object, **_kwargs: object) -> bool:
        """Refuse every emission from a read-only decision."""
        msg = "a drain decision must not emit metrics"
        raise AssertionError(msg)


def _read_only_watch(server: FakeServer) -> tuple[ServerWatch, Admission]:
    """Watch a scripted server with metrics that refuse writes."""
    admission = _draining(b"a")
    watch = _watch(server, admission)
    watch.metrics = _NoMetrics()
    return watch, admission


def test_a_release_decision_writes_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    """The decision selects a token without applying it or journaling."""
    watch, admission = _read_only_watch(FakeServer(load=0))

    # Every reading since second 0 found the same surplus, so it has settled.
    decision = _decide(watch, since={"g1": 0.0})

    assert decision.release_count == 1, "the idle reading covers the one token"
    assert not decision.settling, "nothing is left settling"
    assert decision.remaining is False, "no server-drain group remains after it"
    assert admission.groups["g1"].state is GroupState.SERVER_DRAIN, (
        "the decision did not remove the group"
    )
    assert admission.tokens_held() == 1, "the decision did not return the token"
    assert watch.drain.fault is None, "the decision did not record a retention"
    journal = capsys.readouterr().err
    assert not journal, "the decision did not journal"


def test_a_retention_decision_writes_nothing() -> None:
    """The decision names the hold without recording or returning anything."""
    watch, admission = _read_only_watch(FakeServer(load=1))

    decision = _decide(watch)

    assert decision.release_count == 0, "the visible tree keeps the token"
    assert decision.remaining is True, "the group stays in server drain"
    assert not decision.releases, "the decision selects no group"
    assert watch.drain.fault is None, "the decision did not record a reason"
    assert admission.tokens_held() == 1, "the decision did not release the token"


def test_a_decision_does_not_age_the_clock() -> None:
    """The read-only decision records no drain age."""
    watch, _ = _read_only_watch(FakeServer(load=1))
    watch.drain_age.record(1, now=0.0)

    _decide(watch)

    assert watch.drain_age.since == pytest.approx(0.0), (
        "the decision left the clock alone"
    )


def test_a_probe_fault_propagates_without_recording() -> None:
    """An unreadable cache raises for the command to classify and back off."""
    error = SccacheError("injected transport refusal")
    watch, admission = _read_only_watch(FakeServer(load=error))

    with pytest.raises(SccacheError, match="injected"):
        _decide(watch)

    assert watch.drain.fault is None, "the decision did not record the fault"
    assert watch.drain.attempts == 0, "the decision did not spend an attempt"
    assert admission.tokens_held() == 1, "the decision did not release the token"


def test_a_fresh_surplus_settles_without_releasing() -> None:
    """A first reading with a surplus starts its settle period and returns nothing."""
    watch, admission = _read_only_watch(FakeServer(load=0))

    decision = _decide(watch)

    assert decision.release_count == 0, "one reading never returns a live token"
    assert decision.settling == {"g1": 10.0}, "the settle period starts now"
    assert decision.remaining is False, "no visible work retains the group"
    assert admission.tokens_held() == 1, "the decision did not return the token"
