"""Compiler resolution stays independent of request note transport."""

import ast
import typing as typ
from pathlib import Path

from buildlimits import compiler_resolution, metrics_schema, proxy_notes
from buildlimits.proxy_observation import ProxyObservations


def test_resolution_does_not_depend_on_the_wire_note_adapter() -> None:
    """The resolver must be usable without knowing observation encoding."""
    source = Path("buildlimits/compiler_resolution.py").read_text(encoding="utf-8")
    module = ast.parse(source)
    dependencies = {
        node.module for node in ast.walk(module) if isinstance(node, ast.ImportFrom)
    }
    assert "buildlimits.proxy_notes" not in dependencies, dependencies


def test_failure_vocabulary_is_accepted_by_notes_and_metrics() -> None:
    """Every resolver reason survives both observation validation boundaries."""
    reasons = frozenset(typ.get_args(compiler_resolution.ResolutionFailure.__value__))
    assert reasons == compiler_resolution.RESOLUTION_FAILURES, reasons
    assert reasons == metrics_schema.RESOLUTION_FAILURES, reasons
    for reason in reasons:
        observations = ProxyObservations(counter_ceiling=100)
        fields = proxy_notes.observe_proxy_fields(
            observations, {compiler_resolution.UNRESOLVED_VARIABLE: reason}
        )
        assert fields == {"resolution_failure": reason}, reason


def test_default_metrics_do_not_borrow_unrelated_summary() -> None:
    """Default event delivery always reports its own loss counters."""
    from buildlimits.metrics import Metrics
    from buildlimits.supervisor_telemetry import SupervisorTelemetry, metric_ports

    unrelated = Metrics()
    emitter, summary = metric_ports(SupervisorTelemetry(metrics_summary=unrelated))
    assert emitter is summary, "default summary must track its emitter"
    assert summary is not unrelated, "unrelated loss counters leaked"
