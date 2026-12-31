"""Release preparation preserves token ownership when diagnostics are defective."""

import dataclasses as dc
import typing as typ

import pytest
from hypothesis import given
from hypothesis import strategies as st
from test_server_drain_ports import FakeLedger, FakeProbe, Fakes, _drained

from buildlimits import diagnostic_delivery, drain_guidance, server_drain
from buildlimits.admission import Admission, Group
from buildlimits.cache_backend import DrainObservation
from buildlimits.effects import ReturnToken
from buildlimits.metrics import Metrics

if typ.TYPE_CHECKING:
    from conftest import RecordingSink

    from buildlimits.drain_ports import DrainCommandPorts


def test_formatter_failure_leaves_release_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real ledger retains the token until formatting has succeeded."""
    ledger, _fakes, ports = _release_scene()
    group = ledger.groups["g1"]
    formatter = drain_guidance.release_line

    def fail(*_args: object, **_kwargs: object) -> None:
        """Expose a formatter defect before ownership changes."""
        raise ValueError("bad formatter")

    monkeypatch.setattr(drain_guidance, "release_line", fail)
    with pytest.raises(ValueError, match="bad formatter"):
        server_drain.release_drained_tokens(server_drain.DrainState(), ports)
    assert ledger.groups["g1"] is group, "failure preserves ownership"
    monkeypatch.setattr(drain_guidance, "release_line", formatter)
    assert server_drain.release_drained_tokens(server_drain.DrainState(), ports) == [
        ReturnToken(b"a")
    ], "retry returns the original token"


@given(stale=st.lists(st.booleans(), min_size=1, max_size=12))
def test_release_count_excludes_replaced_identities(stale: list[bool]) -> None:
    """A changed ledger entry cannot return or count the old token."""
    fakes = Fakes(now=[0.0])
    ledger = Admission(cached=True)
    original = [_drained(str(i), bytes([i])) for i in range(len(stale))]
    ledger.groups.update((g.group_id, g) for g in original)
    decision = server_drain.DrainDecision(
        DrainObservation(0, is_verified_empty=True), 0.0, 0, tuple(original), {}, False
    )
    _replace_selected(ledger, original, stale)
    ports = dc.replace(
        fakes.ports(FakeProbe(decision.reading), FakeLedger({})), ledger=ledger
    )
    effects = server_drain._apply_decision(server_drain.DrainState(), decision, ports)
    expected = [
        ReturnToken(g.token)
        for g, replaced in zip(original, stale, strict=True)
        if not replaced
    ]
    assert effects == expected, "only the current identities return"
    records = [
        fields
        for event, fields in fakes.metrics.events
        if event == "server_drain_released"
    ]
    assert [r["released"] for r in records] == ([len(expected)] if expected else []), (
        "report the actual count"
    )
    assert len(ledger.groups) == sum(stale), "replaced identities retain ownership"
    assert all(
        r["held"] == sum(stale) and r["server_drain"] == sum(stale) for r in records
    ), "gauges describe the retained replacement tokens"


@pytest.mark.parametrize(
    "error",
    [OSError("closed"), ValueError("closed stream"), RuntimeError("sink failed")],
)
def test_sink_failures_preserve_committed_returns(
    error: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Independent diagnostic sinks cannot interrupt committed token returns."""
    ledger, fakes, ports = _release_scene()

    def fail(*_args: object, **_kwargs: object) -> None:
        """Reject delivery at the injected sink boundary."""
        raise error

    monkeypatch.setattr(type(fakes.metrics), "emit", fail)
    monkeypatch.setattr(type(fakes.journal), "write", fail)
    assert server_drain.release_drained_tokens(server_drain.DrainState(), ports) == [
        ReturnToken(b"a")
    ], "committed returns reach the caller"
    assert not ledger.groups, "ownership was released once"


@pytest.mark.parametrize("accepted", [True, False, None])
def test_sink_delivery_preserves_explicit_rejection(accepted: bool | None) -> None:
    """An emitter returning False rejected delivery without throwing."""
    assert diagnostic_delivery.deliver(lambda: accepted) is (accepted is not False), (
        "explicit rejection is distinct from a void successful journal call"
    )


def _replace_selected(
    ledger: Admission, original: list[Group], stale: list[bool]
) -> None:
    """Install new identities without changing the saved decision selection."""
    for group, replaced in zip(original, stale, strict=True):
        if replaced:
            ledger.groups[group.group_id] = dc.replace(group, token=b"replacement")


def _release_scene() -> tuple[Admission, Fakes, DrainCommandPorts]:
    """Prepare one drained token and independent diagnostic sink doubles.

    Returns
    -------
    tuple
        Real admission, diagnostic doubles and ports for a verified-empty probe.
    """
    ledger = Admission(cached=True)
    ledger.groups["g1"] = _drained("g1", b"a")
    fakes = Fakes(now=[0.0])
    ports = dc.replace(
        fakes.ports(
            FakeProbe(DrainObservation(0, is_verified_empty=True)), FakeLedger({})
        ),
        ledger=ledger,
    )
    return ledger, fakes, ports


def _settling_scene() -> tuple[
    Admission, Fakes, DrainCommandPorts, server_drain.DrainState
]:
    """Reach a live settlement through the command's public reading seam.

    Returns
    -------
    tuple
        Ledger, observers, ports and the command-created interval state.
    """
    ledger, fakes, ports = _release_scene()
    ports = dc.replace(
        ports, probe=FakeProbe(DrainObservation(0, is_verified_empty=False))
    )
    state = server_drain.DrainState()
    assert not server_drain.release_drained_tokens(state, ports), (
        "start live settlement"
    )
    return ledger, fakes, ports, state


def test_release_report_matches_the_committed_interval(
    metric_sink: RecordingSink,
) -> None:
    """The returned token and journal records share the mature interval."""
    _ledger, fakes, ports, state = _settling_scene()
    fakes.now[0] = 6.0
    ports = dc.replace(ports, metrics=Metrics(metric_sink))
    assert server_drain.release_drained_tokens(state, ports), "the token returns"
    completed = metric_sink.of_event("server_drain_settle")
    released = metric_sink.of_event("server_drain_released")
    assert len(completed) == len(released) == 1, "one committed release is observed"
    assert (
        completed[0]["BUILD_LIMITS_SETTLE_SECONDS"]
        == released[0]["BUILD_LIMITS_SETTLE_SECONDS"]
    ), "wire reports share interval evidence"
    assert float(released[0]["BUILD_LIMITS_SETTLE_SECONDS"]) == pytest.approx(6.0), (
        "the mature duration is preserved"
    )
