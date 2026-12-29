"""Preserve operator diagnostics separately from typed policy faults."""

from pathlib import Path
from unittest import mock

import pytest
from cache_recovery_helpers import gauges
from cache_recovery_machines import scripted_machine

from buildlimits import recovery_command, recovery_reporting
from buildlimits import recovery_policy as policy


@pytest.mark.parametrize("feedback", [policy.Failed, policy.Pending])
def test_diagnostic_text_is_capped_only_at_projection(
    tmp_path: Path, feedback: type[policy.Failed] | type[policy.Pending]
) -> None:
    """The adapter keeps raw evidence and status preserves its existing cap."""
    machine = scripted_machine(tmp_path, [gauges()]).machine
    reason = "cache\n\x1b[31mfailed \u2603" + "x" * 500
    machine._apply(
        policy.Plan(policy.State("accounting"), "account"), feedback(reason), 0.0
    )
    expected = (
        policy.Fault.OPERATION if feedback is policy.Failed else policy.Fault.WAITING
    )
    assert machine.state.last_fault is expected, "policy retains only the category"
    assert machine.transaction.diagnostic_text == reason, (
        "the adapter owns the raw text"
    )
    assert recovery_command.describe(machine.view, 0.0)["last_fault"] == reason[:400], (
        "status caps raw text"
    )
    machine._apply(policy.Plan(machine.state, "account"), policy.Accepted(), 1.0)
    assert machine.state.last_fault is None, "accepted progress clears the category"
    assert machine.transaction.diagnostic_text is None, "accepted progress clears text"
    assert recovery_command.describe(machine.view, 1.0)["last_fault"] is None, (
        "no stale public diagnostic"
    )


def test_same_category_with_changed_text_is_reported(tmp_path: Path) -> None:
    """Journal deduplication compares diagnostic text instead of fault categories."""
    machine = scripted_machine(tmp_path, [gauges()]).machine
    with mock.patch.object(recovery_reporting, "log") as report:
        for reason in ("first", "second", "second"):
            machine._apply(
                policy.Plan(policy.State("accounting"), "account"),
                policy.Failed(reason),
                0.0,
            )
    assert report.call_count == 2, "changed text reports once despite equal categories"
    assert report.call_args_list[-1].args[0] == "cache recovery: second", (
        "retain wording"
    )
