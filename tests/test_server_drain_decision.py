"""The drain poll reads a decision before any command applies it."""

import dataclasses as dc
import typing as typ

import pytest
from test_server_watch import FakeServer, _draining, _watch

from buildlimits import server_drain
from buildlimits.admission import Admission, GroupState
from buildlimits.sccache import SccacheError

if typ.TYPE_CHECKING:
    from buildlimits.server_watch import ServerWatch


def _decide(watch: ServerWatch) -> server_drain.DrainDecision:
    """Read one decision from a watch without applying it."""
    return server_drain.drain_decision(
        watch.server.drain_observation,
        list(watch.admission.groups.values()),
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

    decision = _decide(watch)

    assert decision.release_count == 1, "the idle reading covers the one token"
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


def test_a_decision_does_not_reset_drain_age() -> None:
    """The read-only decision cannot reset recovery-owned drain age."""
    resets: list[None] = []
    watch = dc.replace(
        _watch(FakeServer(load=1), _draining(b"a")),
        reset_drain_age=lambda: resets.append(None),
    )

    _decide(watch)

    assert not resets, "the decision has no reset capability"


def test_a_standalone_watch_forwards_the_reset_callback() -> None:
    """A complete release uses the callback supplied to the watch."""
    resets: list[None] = []
    watch = dc.replace(
        _watch(FakeServer(load=0), _draining(b"a")),
        reset_drain_age=lambda: resets.append(None),
    )

    watch.release_drained_tokens()

    assert resets == [None], "the watch forwards release invalidation"


def test_a_probe_fault_propagates_without_recording() -> None:
    """An unreadable cache raises for the command to classify and back off."""
    error = SccacheError("injected transport refusal")
    watch, admission = _read_only_watch(FakeServer(load=error))

    with pytest.raises(SccacheError, match="injected"):
        _decide(watch)

    assert watch.drain.fault is None, "the decision did not record the fault"
    assert watch.drain.attempts == 0, "the decision did not spend an attempt"
    assert admission.tokens_held() == 1, "the decision did not release the token"
