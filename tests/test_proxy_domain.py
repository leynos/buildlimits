"""Typed domain proxy samples and retry identities have no wire policy."""

from buildlimits.proxy_observation import ProxyObservations, ProxySample
from buildlimits.request_observation import observe_proxy_fields, retry_identity


def test_domain_receives_typed_sample_and_identity() -> None:
    """A repeated typed identity counts only once while in the retry window."""
    identity = retry_identity("a" * 32)
    assert identity is not None, "valid hexadecimal retry key"
    observations = ProxyObservations(counter_ceiling=100)
    assert observations.receive(ProxySample(31, "proxy_unanswered"), identity), (
        "the first report is accepted"
    )
    assert not observations.receive(ProxySample(31, "proxy_unanswered"), identity), (
        "a retry is ignored"
    )
    assert observations.summary.count == 1, "count only the original"
    assert observations.summary.total_ms == 31, "do not double the delay"
    assert observations.summary.failures == {"proxy_unanswered": 1}, (
        "record one failure"
    )


def test_invalid_sample_cannot_cross_the_request_boundary() -> None:
    """Malformed timings and reasons leave typed domain totals unchanged."""
    observations = ProxyObservations(counter_ceiling=100)
    for env in (
        {"BUILD_LIMITS_PROXY_MS": "60001"},
        {"BUILD_LIMITS_COMPILER_UNRESOLVED": "secret"},
    ):
        assert observe_proxy_fields(observations, env) is None, (
            "invalid wire fields produce no sample"
        )
    assert observations.summary.count == 0, "invalid input leaves the count unchanged"
    assert not observations.summary.failures, "reject unrecognized reasons"
    assert retry_identity("secret") is None, (
        "invalid keys cannot suppress later reports"
    )
