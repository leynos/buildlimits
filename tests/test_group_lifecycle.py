"""Exercise drain deadlines and scope evidence through group_control and group_drain."""

import contextlib
import dataclasses as dc
from pathlib import Path

import pytest
from group_drain_helpers import advance_drain
from hypothesis import example, given
from hypothesis import strategies as st
from import_graph_test_helpers import package_closure

from buildlimits import group_drain
from buildlimits.group_control import Population


@dc.dataclass(slots=True)
class Record:
    """Only these two facts are visible to escalation policy."""

    group_id: str = "g1"
    kill_at: float | None = None


@dc.dataclass(slots=True)
class Script:
    """A deterministic control adapter with independently scripted evidence."""

    state: Population = Population.POPULATED
    signals: list[tuple[str, bool]] = dc.field(default_factory=list)
    probes: list[str] = dc.field(default_factory=list)
    fail_signal: bool = False

    def signal_scope(self, group_id: str, *, force: bool) -> None:
        """Record even a failed attempt so retry ordering is observable."""
        self.signals.append((group_id, force))
        if self.fail_signal:
            raise ProcessLookupError

    def observe_population(self, group_id: str) -> Population:
        """Return the observation even when a preceding signal succeeded."""
        self.probes.append(group_id)
        return self.state


@given(
    start=st.integers(min_value=0, max_value=10**9),
    grace=st.integers(min_value=1, max_value=3600),
    retry=st.integers(min_value=0, max_value=3600),
)
def test_retry_preserves_first_deadline(start: int, grace: int, retry: int) -> None:
    """Cancellation retries cannot postpone a due escalation."""
    record = Record()
    script = Script()
    group_drain.terminate(script, record, start, grace)
    group_drain.terminate(script, record, start + min(retry, grace - 1), grace)
    advance_drain(script, [record], set(), start + grace - 1)
    assert script.signals == [("g1", False)] * 2, "still within grace"
    advance_drain(script, [record], set(), start + grace)
    advance_drain(script, [record], set(), start + grace + 1)
    assert script.signals == [("g1", False)] * 2 + [("g1", True)], "escalate once"
    assert not script.probes, "no empty check until the leader exits"


def test_failed_escalation_and_populated_probe_retain_the_group() -> None:
    """Surviving descendants remain covered until explicit empty evidence."""
    record = Record(kill_at=1)
    script = Script(fail_signal=True)
    with pytest.raises(ProcessLookupError):
        advance_drain(script, [record], {"g1"}, 1)
    assert not script.probes, "the failed signal interrupted this pass"
    script.fail_signal = False
    assert not advance_drain(script, [record], {"g1"}, 2), "populated"
    assert script.signals == [("g1", True)] * 2, "retry the failed escalation"
    script.state = Population.POPULATED
    assert not advance_drain(script, [record], {"g1"}, 3), "still live"
    script.state = Population.EMPTY
    assert advance_drain(script, [record], {"g1"}, 4) == ["g1"], "verified"
    assert script.probes == ["g1"] * 3, "one probe per completed tick"


@given(
    actions=st.lists(
        st.tuples(
            st.sampled_from(("terminate", "advance")),
            st.integers(min_value=-100, max_value=100),
            st.booleans(),
            st.sampled_from(tuple(Population)),
            st.booleans(),
        ),
        min_size=1,
        max_size=40,
    ),
    grace=st.integers(min_value=1, max_value=20),
)
@example(actions=[("advance", 0, False, Population.EMPTY, False)], grace=1)
def test_generated_drain_actions_preserve_deadline_and_empty_proof(
    actions: list[tuple[str, int, bool, Population, bool]], grace: int
) -> None:
    """Generated drain calls retain deadlines and require same-tick proof."""
    record = Record()
    script = Script()

    for action, now, fail_signal, population, is_draining in actions:
        script.fail_signal = fail_signal
        script.state = population
        deadline_before = record.kill_at
        signal_count_before = len(script.signals)
        probe_count_before = len(script.probes)

        if action == "terminate":
            with contextlib.suppress(ProcessLookupError):
                group_drain.terminate(script, record, now, grace)
            expected_deadline = (
                deadline_before if deadline_before is not None else now + grace
            )
            assert record.kill_at == expected_deadline, (
                "termination cannot postpone an armed deadline"
            )
            assert script.signals[signal_count_before:] == [("g1", False)], (
                "termination makes one graceful signal attempt"
            )
            continue

        draining = {"g1"} if is_draining else set()
        escalation_due = deadline_before is not None and now >= deadline_before
        if escalation_due and fail_signal:
            with pytest.raises(ProcessLookupError):
                advance_drain(script, [record], draining, now)
            assert record.kill_at == deadline_before, (
                "a failed escalation keeps its deadline armed"
            )
            assert len(script.probes) == probe_count_before, (
                "a failed escalation cannot claim an empty observation"
            )
            assert script.signals[signal_count_before:] == [("g1", True)], (
                "a due deadline gets one failed force attempt"
            )
            continue

        emptied = advance_drain(script, [record], draining, now)
        expected_deadline = None if escalation_due else deadline_before
        assert record.kill_at == expected_deadline, (
            "only a successful due escalation disarms the deadline"
        )
        expected_signal = [("g1", True)] if escalation_due else []
        assert script.signals[signal_count_before:] == expected_signal, (
            "force escalation runs only when the armed deadline is due"
        )
        expected_empty = (
            ["g1"] if is_draining and population is Population.EMPTY else []
        )
        assert emptied == expected_empty, (
            "only a draining group with same-tick empty evidence is reported"
        )
        assert script.probes[probe_count_before:] == (["g1"] if is_draining else []), (
            "only draining groups receive a population observation"
        )


def test_deadlines_have_no_linux_control_dependencies() -> None:
    """Keep control callbacks injectable even through transitive imports."""
    closure = package_closure(
        Path(__file__).parents[1] / "buildlimits", ("group_drain",)
    )
    forbidden = {"groups", "group_scope", "systemd", "cgroups", "launch"}
    assert "group_control" in closure, "the policy uses typed control observations"
    assert not closure & forbidden, "only the adapter may own Linux resources"


def test_production_drain_sequence_preserves_per_record_order() -> None:
    """The tested sequence signals each scope immediately before its observation."""
    from unittest import mock

    from buildlimits.group_control import ScopeControl

    control = mock.create_autospec(ScopeControl, instance=True, spec_set=True)
    control.observe_population.return_value = Population.EMPTY
    records = [Record("first", 0.0), Record("second", 0.0)]
    assert group_drain.signal_due_and_observe_empty(
        control,
        records,
        {"first", "second"},
        1.0,
    ) == ["first", "second"], "the production sequence retains registry order"
    expected = [
        call
        for scope in ("first", "second")
        for call in (
            mock.call.signal_scope(scope, force=True),
            mock.call.observe_population(scope),
        )
    ]
    assert control.mock_calls == expected, (
        "each escalation precedes its own probe before the next record"
    )


def test_placement_inputs_bind_explicit_guard_observations() -> None:
    """Placement callbacks need no group owner and retain their supplied inputs."""
    from unittest import mock

    from buildlimits import group_wiring

    clock = mock.Mock()
    notice = mock.Mock()
    refresh = mock.Mock()
    inputs = group_wiring.placement_inputs(clock, notice, refresh)
    inputs.refresh_guard()
    refresh.assert_called_once_with()
    assert inputs.wall_clock is clock, "placement must use the injected clock"
    assert inputs.cache_notice is notice, "placement must use the injected notice"
