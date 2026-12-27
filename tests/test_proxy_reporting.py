"""Follow real proxy queries through the wire to a direct supervisor."""

import json
import socket
from pathlib import Path

import pytest
from request_helpers import compile_request
from supervisor_helpers import one_slot_supervisor

from buildlimits import frame_payload, proxy_observation
from buildlimits.adapter_invocation import encode_compile_request
from buildlimits.compiler_resolution import (
    PROXY_ID_VARIABLE,
    PROXY_MS_VARIABLE,
    prepare_request_environment,
)
from buildlimits.effect_dispatch import record_admitted
from buildlimits.protocol import decode_request, encode_request


@pytest.mark.parametrize(
    ("answer", "failure"),
    [
        ("sleep 0.05; echo /missing", "proxy_answer_unusable"),
        ("exit 1", "proxy_unanswered"),
        ('sleep 0.05; echo "$PWD"', None),
    ],
)
def test_received_proxy_observation(
    tmp_path: Path, answer: str, failure: str | None
) -> None:
    """A cancelled first transmission counts once even when sent again."""
    rustup = tmp_path / "rustup"
    rustup.write_text(f"#!/bin/sh\n{answer}\n", encoding="utf-8")
    rustup.chmod(0o755)
    proxy = tmp_path / "rustc"
    proxy.symlink_to(rustup)
    compiler = tmp_path / "bin" / "rustc"
    compiler.parent.mkdir()
    compiler.touch(mode=0o755)
    request = compile_request()
    request.env.update(prepare_request_environment((str(proxy),), {}, str(tmp_path)))
    frame = encode_compile_request(request)
    with one_slot_supervisor() as host, socket.socket(socket.AF_UNIX) as listener:
        listener.bind("")
        listener.listen()
        supervisor = host.supervisor
        for cancelled in (True, False):
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(listener.getsockname())
                client.sendall(frame)
                entry = supervisor.requests.accept(listener, supervisor.status)
                assert entry is not None, "the supervisor accepted the frame"
                summary = json.loads(json.dumps(supervisor.status()))["proxy_lookup"]
                assert summary["count"] == 1, summary
                assert summary["failures"] == ({failure: 1} if failure else {}), summary
                if cancelled:
                    supervisor.requests.cancel_queued(entry.request_id)
                    [cancelled_lookup] = host.sink.of_event("proxy_lookup")
                    assert not host.sink.of_event("request_admitted"), (
                        "the lookup metric precedes any successful placement"
                    )
                else:
                    record_admitted(supervisor, entry, cached=False)
        [metric] = host.sink.of_event("proxy_lookup")
        assert metric == cancelled_lookup, "a retry preserves the original sample"
        assert metric.get("BUILD_LIMITS_RESOLUTION_FAILURE") == failure, metric
        elapsed = float(metric["BUILD_LIMITS_PROXY_SECONDS"])
        assert elapsed == summary["total_ms"] / 1000, metric
        [admitted] = host.sink.of_event("request_admitted")
        assert "BUILD_LIMITS_PROXY_SECONDS" not in admitted, admitted
        if failure is None:
            assert elapsed >= 0.05, "the real proxy delay reaches the journal"


def test_optional_timing_at_frame_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request fitting exactly without timing still round-trips."""
    request = compile_request()
    original = encode_request(request)
    monkeypatch.setattr(frame_payload, "MAX_FRAME_BYTES", len(original) - 4)
    request.env[PROXY_ID_VARIABLE] = "a" * 32
    request.env[PROXY_MS_VARIABLE] = "123"
    assert decode_request(encode_compile_request(request)[4:]) == compile_request(), (
        "optional telemetry must not break admission"
    )


def test_retry_window_refreshes_only_recent_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Activity keeps the first lookup resident while the second ages out."""
    monkeypatch.setattr(proxy_observation, "RETRY_WINDOW", 2)
    observations = proxy_observation.ProxyObservations()
    for identity in "abacb":
        observations.receive({PROXY_ID_VARIABLE: identity * 32, PROXY_MS_VARIABLE: "1"})
    assert observations.summary.count == 4, "only the repeated a is still present"
