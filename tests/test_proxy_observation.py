"""Resolution notes are optional and independent of outcome recording."""

import pytest
from request_helpers import launch_pending
from supervisor_helpers import one_slot_supervisor

from buildlimits.compiler_resolution import UNRESOLVED_VARIABLE
from buildlimits.effect_dispatch import record_admitted
from buildlimits.protocol import decode_request, encode_request
from buildlimits.proxy_notes import PROXY_MS_VARIABLE, proxy_sample_fields
from buildlimits.request_observation import record_proxy_sample


def test_direct_host_counts_only_timings_but_reports_all_failures() -> None:
    """An explicit toolchain fails resolution without running the proxy."""
    with one_slot_supervisor() as host:
        observed = []
        for env in (
            {PROXY_MS_VARIABLE: "3500"},
            {PROXY_MS_VARIABLE: "10000", UNRESOLVED_VARIABLE: "proxy_unanswered"},
            {UNRESOLVED_VARIABLE: "toolchain_argument"},
        ):
            sample = record_proxy_sample(host.supervisor.requests.proxy, env)
            assert sample is not None, "each valid observation is accepted"
            observed.append(proxy_sample_fields(sample))
            record_admitted(
                host.supervisor, launch_pending(("rustc",), env), cached=False
            )
        summary = host.supervisor.status()["proxy_lookup"]
        assert isinstance(summary, dict), "the status carries a summary"
        assert summary["count"] == 2, "only actual queries contribute duration"
        assert summary["total_ms"] == 3500 + 10000, "failed queries count too"
        assert summary["max_ms"] == 10000, "the slowest query sets the peak"
        assert summary["failures"] == {
            "proxy_unanswered": 1,
            "toolchain_argument": 1,
        }, "failures before lookup are still reported"
        success, timeout, explicit = observed
        assert success == {"proxy_seconds": 3.5}, "convert elapsed time to seconds"
        assert timeout == {
            "proxy_seconds": 10.0,
            "resolution_failure": "proxy_unanswered",
        }, "a timed-out lookup reports both duration and reason"
        assert explicit == {"resolution_failure": "toolchain_argument"}, (
            "an explicit toolchain has no lookup duration"
        )
        admitted = host.sink.of_event("request_admitted")
        assert len(admitted) == 3, admitted
        assert all("BUILD_LIMITS_PROXY_SECONDS" not in event for event in admitted), (
            "avoid counting a lookup twice"
        )


@pytest.mark.parametrize(
    ("duration", "reason"),
    [
        ("60001", "proxy_unanswered"),
        ("-1", "proxy_unanswered"),
        ("\u0661", "proxy_unanswered"),
        ("9" * 5000, "proxy_unanswered"),
        ("31", "/secret/path"),
    ],
)
def test_invalid_note_is_discarded_without_refusing_admission(
    duration: str, reason: str
) -> None:
    """Untrusted telemetry never becomes a label or changes admission."""
    env = {PROXY_MS_VARIABLE: duration, UNRESOLVED_VARIABLE: reason}
    entry = launch_pending(("rustc",), env)
    assert decode_request(encode_request(entry.request)[4:]) == entry.request, (
        "valid request"
    )
    with one_slot_supervisor() as host:
        before = host.supervisor.status()["proxy_lookup"]
        record_proxy_sample(host.supervisor.requests.proxy, env)
        record_admitted(host.supervisor, entry, cached=False)
        assert host.supervisor.status()["proxy_lookup"] == before, "no sample"
        [event] = host.sink.of_event("request_admitted")
        assert "BUILD_LIMITS_RESOLUTION_FAILURE" not in event, event
        assert "BUILD_LIMITS_PROXY_SECONDS" not in event, event
