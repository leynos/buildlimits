"""Protect the production warning route and proxy observation boundaries."""

import dataclasses as dc
import socket
import typing as typ
from pathlib import Path, PurePosixPath
from unittest import mock

import pytest
from journal_fixtures import journal_receiver
from request_helpers import compile_request
from supervisor_helpers import one_slot_supervisor

from buildlimits import adapter_proxy, config, frame_payload, service, status
from buildlimits.adapter_invocation import encode_compile_request
from buildlimits.journal_native import JournalSink
from buildlimits.metrics import Metrics
from buildlimits.protocol import ProtocolError
from buildlimits.proxy_notes import PROXY_ID_VARIABLE, PROXY_MS_VARIABLE
from buildlimits.request_observation import record_proxy_sample
from buildlimits.supervisor_telemetry import SupervisorTelemetry, metric_ports

if typ.TYPE_CHECKING:
    from buildlimits.supervisor import Supervisor


def test_service_metric_losses_use_the_native_warning_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The actual service composition emits warning-priority native datagrams."""
    sink = JournalSink(tmp_path / "j", identifier="build-limits-supervisor")
    monkeypatch.setattr(sink, "emit", mock.Mock(return_value=False))
    monkeypatch.setattr(service, "JournalSink", lambda **_kwargs: sink)
    monkeypatch.setattr(service.cgroups, "own_path", lambda: PurePosixPath("/fixture"))
    blocking_log = mock.Mock()
    monkeypatch.setattr(service, "log", blocking_log)

    def serve(supervisor: Supervisor, _own: PurePosixPath) -> int:
        """Refuse one production metric without starting host services."""
        assert not supervisor.metrics.emit("supervisor_started"), (
            "the unavailable metric transport reports loss"
        )
        return 0

    monkeypatch.setattr(service, "_serve", serve)
    with journal_receiver(tmp_path / "j") as receiver:
        assert service._supervise(config.SupervisorConfig()) == 0, (
            "the service preserves a successful exit after metric loss"
        )
        record = receiver.recv(8192).decode("ascii").splitlines()
        assert "PRIORITY=4" in record, "the native diagnostic uses warning priority"
        assert any(line.startswith("MESSAGE=") for line in record), (
            "the native diagnostic includes a readable message"
        )
    blocking_log.assert_not_called()


def test_default_identities_are_distinct_valid_wire_values() -> None:
    """Two default lookups cannot collide in the supervisor retry window."""
    first = adapter_proxy.new_proxy_identity()
    second = adapter_proxy.DEFAULT_PROXY_LOOKUP_SETTINGS.proxy_identity_factory()
    for identity in (first, second):
        assert len(identity) == 32, "retry identity has the fixed wire length"
        assert set(identity) <= set("0123456789abcdef"), (
            "retry identity contains only lowercase hexadecimal digits"
        )
    assert first != second, "separate default lookups receive distinct retry identities"


@pytest.mark.parametrize("with_notes", [False, True])
def test_oversize_fallback_propagates_when_the_request_cannot_fit(
    monkeypatch: pytest.MonkeyPatch, *, with_notes: bool
) -> None:
    """Missing optional notes or a still oversized retry must refuse encoding."""
    request = dc.replace(compile_request(), argv=("rustc", "x" * 1000))
    if with_notes:
        request.env.update({PROXY_ID_VARIABLE: "a" * 32, PROXY_MS_VARIABLE: "42"})
    monkeypatch.setattr(frame_payload, "MAX_FRAME_BYTES", 100)
    with pytest.raises(ProtocolError):
        encode_compile_request(request)


def test_status_reads_leave_proxy_and_delivery_state_unchanged() -> None:
    """Repeated status queries expose counters without updating them."""
    with one_slot_supervisor() as host:
        supervisor = host.supervisor
        record_proxy_sample(
            supervisor.requests.proxy,
            {PROXY_MS_VARIABLE: "42", PROXY_ID_VARIABLE: "a" * 32},
        )
        before = dc.asdict(supervisor.requests.proxy.summary)
        retry_before = tuple(supervisor.requests.proxy._recent)
        first = status.describe(supervisor)
        second = status.describe(supervisor)
        assert first["proxy_lookup"] == second["proxy_lookup"] == before, (
            "status reads preserve proxy counters"
        )
        assert first["metric_delivery"] == second["metric_delivery"], (
            "status reads preserve delivery counters"
        )
        assert dc.asdict(supervisor.requests.proxy.summary) == before, (
            "status leaves the observation collector unchanged"
        )
        assert tuple(supervisor.requests.proxy._recent) == retry_before, (
            "status leaves retry-window order unchanged"
        )


def test_concrete_emitter_supplies_its_own_summary() -> None:
    """An injected validating emitter keeps its delivery counters visible."""
    emitter = Metrics()
    ports = metric_ports(SupervisorTelemetry(metrics=emitter))
    assert ports.emitter is ports.summary is emitter, (
        "a concrete emitter owns both metric delivery and its summary"
    )


def test_custom_emit_only_port_can_omit_its_summary() -> None:
    """Embedding a custom metric port preserves the documented optional summary."""
    emitter = mock.Mock()
    ports = metric_ports(SupervisorTelemetry(metrics=emitter))
    assert ports.emitter is emitter, "custom metric delivery retains the supplied port"
    assert ports.summary is None, "custom emit-only ports may omit a summary"


def test_two_real_default_identity_lookups_are_counted_separately(
    tmp_path: Path,
) -> None:
    """Two real proxy calls cross the request wire in one supervisor lifetime."""
    rustup = tmp_path / "rustup"
    rustup.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    rustup.chmod(0o755)
    proxy = tmp_path / "rustc"
    proxy.symlink_to(rustup)
    with one_slot_supervisor() as host, socket.socket(socket.AF_UNIX) as listener:
        listener.bind("")
        listener.listen()
        for _ in range(2):
            request = compile_request()
            request.env.update(
                adapter_proxy.prepare_compile_environment(
                    (str(proxy),), {}, str(tmp_path)
                )
            )
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(listener.getsockname())
                client.sendall(encode_compile_request(request))
                entry = host.supervisor.requests.accept(
                    listener, host.supervisor.status
                )
                assert entry is not None, (
                    "the supervisor accepts each default-identity declaration"
                )
                host.supervisor.requests.cancel_queued(entry.request_id)
        summary = host.supervisor.status()["proxy_lookup"]
        assert isinstance(summary, dict), "status exposes the proxy observation summary"
        assert summary["count"] == 2, "both default-identity lookups are counted"
        assert len(host.sink.of_event("proxy_lookup")) == 2, (
            "both default-identity lookups emit their own metric"
        )
