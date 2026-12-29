"""Supplied descriptor observations and presentation-only projection."""

import dataclasses as dc
from pathlib import Path
from unittest import mock

import pytest
from graceful_stop_helpers import build_running
from status_snapshot_helpers import idle_snapshot

from buildlimits import (
    admission_readiness,
    descriptors,
    status,
    status_readiness,
    status_snapshot,
    supervisor_status,
)
from buildlimits.descriptor_budget import DescriptorBudget
from buildlimits.status_sampling import DescriptorProbes, Inputs, Source


@pytest.mark.parametrize("fails", [False, True])
def test_sampling_uses_supplied_process_probes(tmp_path: Path, *, fails: bool) -> None:
    """Injected observations determine gauges without enumerating the host."""
    supervisor, _ = build_running(tmp_path, lambda: 10.0)
    opened = mock.Mock(
        side_effect=OSError(13, "denied") if fails else None,
        return_value=(0, 1, 2),
    )
    limits = mock.Mock(return_value=(123, 456))
    try:
        with mock.patch.object(
            descriptors,
            "open_descriptors_except",
            side_effect=AssertionError("unexpected host enumeration"),
        ):
            snapshot = status.collect(
                supervisor_status.bind(supervisor),
                10.0,
                probes=DescriptorProbes(limits, opened),
            )
    finally:
        supervisor.selector.close()
    limits.assert_called_once_with()
    opened.assert_called_once_with()
    gauges = snapshot.diagnostics.descriptors
    assert gauges["soft"] == 123 and gauges["hard"] == 456, "use supplied limits"
    assert gauges["open"] == (None if fails else 3), "report supplied usage"
    assert gauges["sampling_errno"] == (13 if fails else None), "retain probe failure"


def test_projection_reads_captured_readiness() -> None:
    """Rendering twice neither probes the host nor reclassifies the ledger."""
    snapshot = idle_snapshot()
    readiness = status_readiness.classify(snapshot)
    with (
        mock.patch.object(
            admission_readiness,
            "classify",
            side_effect=AssertionError("projection reclassified readiness"),
        ),
        mock.patch.object(
            descriptors,
            "open_descriptors_except",
            side_effect=AssertionError("projection enumerated descriptors"),
        ),
    ):
        first = status_snapshot.project(snapshot, readiness=readiness)
        second = status_snapshot.project(snapshot, readiness=readiness)
    assert first == second, "render the captured observations consistently"
    assert first is not second, "each consumer receives an independent document"


def test_sampler_requires_only_captured_inputs() -> None:
    """Sampling works with captured data and a budget without a supervisor."""
    captured = idle_snapshot()
    budget = mock.Mock(spec=DescriptorBudget)
    budget.describe.return_value = {"open": 2}
    inputs = Inputs(
        pool=captured.pool,
        cache=captured.cache,
        recovery=captured.recovery,
        lifecycle=captured.lifecycle,
        queued=captured.queued,
        groups=captured.groups,
        descriptor_budget=budget,
        retained=7,
        outcomes=None,
        retention=None,
    )
    reader = mock.Mock(return_value=inputs)
    result = status.collect(
        Source(reader),
        23.0,
        probes=DescriptorProbes(lambda: (100, 200), lambda: (1, 2)),
    )
    reader.assert_called_once_with(23.0)
    budget.describe.assert_called_once_with(
        7,
        sample={
            "soft": 100,
            "hard": 200,
            "open": 2,
            "soft_limit": 100,
            "hard_limit": 200,
            "sampling_errno": None,
        },
    )
    assert result.pool is captured.pool, "preserve the supplied ledger observation"
    assert result.diagnostics.descriptors == {"open": 2}, "use the budget projection"


def test_snapshot_construction_does_not_classify() -> None:
    """Constructing or replacing observations performs no readiness work."""
    with mock.patch.object(
        admission_readiness,
        "classify",
        side_effect=AssertionError("data construction classified readiness"),
    ):
        original = idle_snapshot()
        changed = dc.replace(
            original, lifecycle=dc.replace(original.lifecycle, closing=True)
        )
    assert changed.lifecycle.closing, "replacement stores the supplied observation"
    assert not original.lifecycle.closing, "replacement preserves the original"
