"""Compiler resolution stays independent of request note transport."""

import ast
import typing as typ
from pathlib import Path
from unittest import mock

from buildlimits import (
    compiler_resolution,
    metrics_schema,
    proxy_notes,
    resolution_failure,
)
from buildlimits.proxy_observation import ProxyObservations
from buildlimits.request_observation import record_proxy_sample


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
    reasons = frozenset(typ.get_args(resolution_failure.ResolutionFailure.__value__))
    assert reasons == compiler_resolution.RESOLUTION_FAILURES, reasons
    assert reasons == metrics_schema.RESOLUTION_FAILURES, reasons
    assert reasons == proxy_notes._FAILURES, "request reasons must match exactly"
    for reason in reasons:
        observations = ProxyObservations(counter_ceiling=100)
        sample = record_proxy_sample(
            observations, {compiler_resolution.UNRESOLVED_VARIABLE: reason}
        )
        fields = None if sample is None else proxy_notes.proxy_sample_fields(sample)
        assert fields == {"resolution_failure": reason}, reason


def test_default_metrics_do_not_borrow_unrelated_summary() -> None:
    """Default event delivery always reports its own loss counters."""
    from buildlimits.metrics import Metrics
    from buildlimits.supervisor_telemetry import SupervisorTelemetry, metric_ports

    unrelated = Metrics()
    emitter, summary = metric_ports(SupervisorTelemetry(metrics_summary=unrelated))
    assert emitter is summary, "default summary must track its emitter"
    assert summary is not unrelated, "unrelated loss counters leaked"


def test_production_preparation_uses_the_injected_identity_loss_sink() -> None:
    """An identity failure reaches the configured sink on the production path."""
    from buildlimits import adapter_proxy

    warnings: list[str] = []

    unavailable = mock.Mock(side_effect=OSError("random source unavailable"))

    env = adapter_proxy.prepare_compile_environment(
        (),
        {},
        "/",
        settings=adapter_proxy.ProxyLookupSettings(
            proxy_identity_factory=unavailable, warn=warnings.append
        ),
    )
    assert env[compiler_resolution.UNRESOLVED_VARIABLE] == "no_compiler", env
    assert warnings == ["buildlimits: proxy retry identity unavailable"], warnings


def test_decoding_and_projection_do_not_count_the_sample() -> None:
    """Only the explicit counting command advances supervisor observations."""
    observations = ProxyObservations(counter_ceiling=100)
    sample = proxy_notes.decode_proxy_sample({proxy_notes.PROXY_MS_VARIABLE: "42"})
    assert sample is not None, "valid proxy timing must decode"
    assert proxy_notes.proxy_sample_fields(sample) == {"proxy_seconds": 0.042}, sample
    assert observations.summary.count == 0, observations.summary
    assert observations.receive(sample, None), "first sample must count"
    assert observations.summary.count == 1, observations.summary
