"""Follow real proxy queries through the wire to a direct supervisor."""

import json
import socket
import threading
from pathlib import Path

import pytest
from request_helpers import compile_request
from supervisor_helpers import one_slot_supervisor

from buildlimits import adapter_proxy, frame_payload, proxy_observation
from buildlimits.adapter_invocation import encode_compile_request
from buildlimits.compiler_resolution import PROXY_ID_VARIABLE, PROXY_MS_VARIABLE
from buildlimits.effect_dispatch import record_admitted
from buildlimits.metrics import Metrics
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
    request.env.update(
        adapter_proxy.prepare_compile_environment(
            (str(proxy),),
            {},
            str(tmp_path),
            settings=adapter_proxy.ProxyLookupSettings(
                proxy_identity_factory=lambda: "b" * 32
            ),
        )
    )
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
    assert observations.summary.count == 4, "b is counted again after eviction"


def _two_entry_window(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[proxy_observation.ProxyObservations, str, str, str]:
    """Seed a two-entry retry window and return its three test identities.

    Returns
    -------
    tuple[ProxyObservations, str, str, str]
        The window and the first, second and third identities.
    """
    monkeypatch.setattr(proxy_observation, "RETRY_WINDOW", 2)
    observations = proxy_observation.ProxyObservations()
    first, second, third = (letter * 32 for letter in "abc")
    observations.remember(first)
    observations.remember(second)
    return observations, first, second, third


def test_repeat_queries_and_updates_have_distinct_recency_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A query is read-only, while the named update refreshes a repeated token."""
    observations, first, second, third = _two_entry_window(monkeypatch)

    assert observations.is_repeat(first), "the identifier is in the window"
    observations.remember(third)
    assert not observations.is_repeat(first), "the oldest identifier was evicted"
    assert observations.is_repeat(second), "the second identifier stayed recent"

    observations, first, second, third = _two_entry_window(monkeypatch)
    observations.remember(first)
    observations.remember(third)
    assert observations.is_repeat(first), "the refreshed identifier stays recent"
    assert not observations.is_repeat(second), "the unrefreshed identifier was evicted"


def test_non_hexadecimal_identity_is_never_deduplicated() -> None:
    """Malformed identifiers cannot make a later observation disappear."""
    observations = proxy_observation.ProxyObservations()
    env = {PROXY_ID_VARIABLE: "g" * 32, PROXY_MS_VARIABLE: "1"}

    observations.receive(env)
    observations.receive(env)

    assert observations.summary.count == 2, "both uncorrelated samples count"


def test_failed_metric_warning_does_not_block_request_acceptance() -> None:
    """A blocked diagnostic cannot hold a lookup ahead of admission."""
    warning_started = threading.Event()
    release_warning = threading.Event()
    accepted = threading.Event()
    results = []

    class UndeliveredSink:
        """Report a lost native journal datagram."""

        @staticmethod
        def emit(_record, **_options: object) -> bool:
            """Refuse the metric without raising."""
            return False

    def blocked_warning(_message: str) -> None:
        """Model a warning stream that stays blocked until the test releases it."""
        warning_started.set()
        release_warning.wait()

    request = compile_request()
    request.env[PROXY_ID_VARIABLE] = "a" * 32
    request.env[PROXY_MS_VARIABLE] = "42"
    frame = encode_request(request)
    with one_slot_supervisor() as host, socket.socket(socket.AF_UNIX) as listener:
        listener.bind("")
        listener.listen()
        host.supervisor.requests.metrics = Metrics(
            UndeliveredSink(), warn=blocked_warning
        )

        def accept() -> None:
            """Receive the request and expose when admission returned."""
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(listener.getsockname())
                client.sendall(frame)
                results.append(
                    host.supervisor.requests.accept(listener, host.supervisor.status)
                )
                accepted.set()

        worker = threading.Thread(target=accept)
        worker.start()
        try:
            assert accepted.wait(1), "metric failure warning does not block admission"
            assert warning_started.wait(1), "the diagnostic still runs asynchronously"
        finally:
            release_warning.set()
            worker.join(timeout=2)

    assert not worker.is_alive(), "the request receiver has completed"
    assert len(results) == 1 and results[0] is not None, "the request was admitted"
