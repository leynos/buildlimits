"""Settlement transitions describe committed releases across preparation failures."""

import copy
import dataclasses as dc
import typing as typ
from unittest import mock

import pytest
from test_drain_release_transaction import _settling_scene

from buildlimits import drain_guidance, server_drain, server_release
from buildlimits.cache_backend import DrainObservation
from buildlimits.effects import ReturnToken
from buildlimits.sccache import SccacheError

if typ.TYPE_CHECKING:
    from test_server_drain_ports import FakeProbe

    from buildlimits.admission import Admission


@pytest.mark.parametrize(
    "failure_point", ["formatter", "settlement wording", "identity", "counts"]
)
def test_live_surplus_formatter_failure_preserves_settlement(
    failure_point: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retry retains the mature interval and emits completion exactly once."""
    ledger, fakes, ports, state = _settling_scene()
    fakes.now[0] = 6.0
    before = copy.deepcopy(state)
    records = list(fakes.metrics.events)
    lines = list(fakes.journal.lines)
    with monkeypatch.context() as patch:
        _fail_preparation(patch, ledger, failure_point)
        with pytest.raises(ValueError, match="bad preparation"):
            server_drain.release_drained_tokens(state, ports)
    assert ledger.groups.keys() == {"g1"}, "ownership remains held"
    assert state == before, "failed preparation preserves the mature interval"
    assert fakes.metrics.events == records, "failed preparation emits no transition"
    assert fakes.journal.lines == lines, "failed preparation emits no release line"
    assert server_drain.release_drained_tokens(state, ports) == [ReturnToken(b"a")], (
        "retry immediately consumes the previously mature interval"
    )
    assert not state.settling_since and not ledger.groups, "release commits once"
    completed = [
        fields
        for event, fields in fakes.metrics.events
        if event == "server_drain_settle" and fields.get("settle_released")
    ]
    assert len(completed) == 1 and completed[0]["settle_seconds"] == pytest.approx(
        6.0
    ), "one completed transition keeps the full elapsed time"


def _fail_preparation(patch: pytest.MonkeyPatch, ledger: Admission, point: str) -> None:
    """Inject errors into real preparation seams before ownership changes."""
    failure = mock.Mock(side_effect=ValueError("bad preparation"))
    match point:
        case "formatter":
            patch.setattr(drain_guidance, "release_line", failure)
        case "settlement wording":
            patch.setattr(drain_guidance, "settlement_lines", failure)
        case "counts":
            patch.setattr(type(ledger), "counts", failure)
        case _:
            groups = mock.Mock(wraps=ledger.groups)
            groups.get = failure
            patch.setattr(ledger, "groups", groups)


def test_replaced_identity_never_completes_the_old_settlement() -> None:
    """A mature saved decision cannot complete a replacement group's interval."""
    ledger, fakes, ports, state = _settling_scene()
    original = ledger.groups["g1"]
    fakes.now[0] = 6.0
    decision = server_drain.drain_decision(
        ports.probe.drain_observation,
        tuple(ledger.groups.values()),
        since=state.settling_since,
        clock=ports.settlement_clock,
    )
    ledger.groups["g1"] = dc.replace(original, token=b"replacement")
    assert not server_drain._apply_decision(state, decision, ports), (
        "retain replacement"
    )
    assert ledger.groups["g1"].token == b"replacement", "ownership remains current"
    assert not any(
        fields.get("settle_released") for _event, fields in fakes.metrics.events
    ), "stale selections do not complete"


def test_last_drain_disappearance_reports_interrupted_settlement_once() -> None:
    """Removing the last waiting group ends its public settling interval visibly."""
    ledger, fakes, ports, state = _settling_scene()
    ledger.groups.clear()
    fakes.now[0] = 3.0
    assert not server_drain.release_drained_tokens(state, ports), (
        "nothing owns a return"
    )
    restarts = fakes.metrics.transitions("settle_restarted")
    assert len(restarts) == 1, "disappearance interrupts the interval visibly"
    assert restarts[0]["settle_reason"] == "unselected", (
        "no probe failed when selection disappeared"
    )
    assert restarts[0]["settle_seconds"] == pytest.approx(3.0), "use settlement time"
    assert not state.settling_since, "the absent group leaves no interval"
    recorded = list(fakes.metrics.events)
    assert not server_drain.release_drained_tokens(state, ports), "absence stays quiet"
    assert fakes.metrics.events == recorded, "clear the run after one interruption"


@pytest.mark.parametrize("interruption", ["failed probe", "no drain", "unselected"])
def test_failed_reporting_never_revives_an_interrupted_settlement(
    interruption: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupted interval ends even when describing its end raises."""
    ledger, fakes, ports, state = _settling_scene()
    group = ledger.groups["g1"]
    probe = typ.cast("FakeProbe", ports.probe)
    surplus = probe.outcome
    fakes.now[0] = 3.0
    match interruption:
        case "failed probe":
            probe.outcome = SccacheError("unreadable")
        case "no drain":
            ledger.groups.clear()
        case _:
            probe.outcome = DrainObservation(1, is_verified_empty=False)
    with monkeypatch.context() as patch:
        _fail_preparation(patch, ledger, "settlement wording")
        with pytest.raises(ValueError, match="bad preparation"):
            server_drain.release_drained_tokens(state, ports)
    assert not state.settling_since, "the disqualifying reading ends the interval"

    probe.outcome = surplus
    ledger.groups["g1"] = group
    restart = 6.0
    fakes.now[0] = restart
    assert not server_drain.release_drained_tokens(state, ports), (
        "time before the interruption earns no credit"
    )
    assert ledger.groups.keys() == {"g1"}, "the token stays held while it settles"
    fakes.now[0] = restart + server_release.RELEASE_SETTLE_SECONDS
    assert server_drain.release_drained_tokens(state, ports) == [ReturnToken(b"a")], (
        "one unbroken interval after the interruption releases the token"
    )
