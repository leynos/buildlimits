"""Recovery guidance reads the injected outlook and drain state through narrow seams.

These tests retain the command and status contracts independently of the
probe, journal and gauge tests in test_server_drain_ports.
"""

from test_server_drain_ports import FakeLedger, FakeProbe, Fakes, _drained

from buildlimits import drain_faults, drain_status, server_drain
from buildlimits.cache_backend import LiveCacheWorkError
from buildlimits.drain_guidance import PENDING_LIVE_WORK_ACTION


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
