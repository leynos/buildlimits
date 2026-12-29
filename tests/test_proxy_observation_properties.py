"""Generated invariants for bounded proxy observations and frame fallback."""

import dataclasses as dc
from unittest import mock

from hypothesis import example, given
from hypothesis import strategies as st
from request_helpers import compile_request

from buildlimits import (
    compiler_resolution,
    frame_payload,
    metrics_schema,
    proxy_notes,
    proxy_observation,
)
from buildlimits.adapter_invocation import encode_compile_request
from buildlimits.metrics_schema import MAX_COUNTER
from buildlimits.protocol import decode_request, encode_request
from buildlimits.request_observation import record_proxy_sample


def _advance_recent_model(recent: list[str], identity: str, window: int) -> bool:
    """Refresh or insert one identity in the small reference LRU.

    Returns
    -------
    bool
        Whether the identity was already present before this update.
    """
    if identity in recent:
        recent.remove(identity)
        recent.append(identity)
        return True
    recent.append(identity)
    if len(recent) > window:
        recent.pop(0)
    return False


@example(raw="60001")
@example(raw="-1")
@example(raw="\u0661")
@example(raw="60000")
@given(raw=st.text(max_size=128))
def test_proxy_duration_parser_is_bounded_for_arbitrary_text(raw: str) -> None:
    """Only ASCII decimal observations within the duration ceiling survive."""
    sample = record_proxy_sample(
        proxy_observation.ProxyObservations(counter_ceiling=MAX_COUNTER),
        {proxy_notes.PROXY_MS_VARIABLE: raw},
    )
    fields = None if sample is None else proxy_notes.proxy_sample_fields(sample)
    if fields is not None:
        elapsed = fields["proxy_seconds"]
        assert isinstance(elapsed, float), fields
        assert 0 <= elapsed <= proxy_notes.MAX_PROXY_MS / 1000, elapsed
        assert raw.isascii() and raw.isdecimal(), raw


@given(elapsed=st.integers(min_value=0, max_value=proxy_notes.MAX_PROXY_MS))
def test_proxy_duration_parser_round_trips_every_allowed_integer(
    elapsed: int,
) -> None:
    """Every allowed millisecond value has one accepted decimal encoding."""
    sample = record_proxy_sample(
        proxy_observation.ProxyObservations(counter_ceiling=MAX_COUNTER),
        {proxy_notes.PROXY_MS_VARIABLE: str(elapsed)},
    )
    fields = None if sample is None else proxy_notes.proxy_sample_fields(sample)
    assert fields == {"proxy_seconds": elapsed / 1000}, fields


@given(
    identities=st.lists(
        st.sampled_from(tuple(f"{value:032x}" for value in range(5))),
        max_size=200,
    )
)
def test_retry_window_matches_a_recent_identifier_model(
    identities: list[str],
) -> None:
    """A repeated token counts again only after leaving the recency window."""
    window = 3
    observations = proxy_observation.ProxyObservations(
        counter_ceiling=MAX_COUNTER, retry_window=window
    )
    recent: list[str] = []
    counted = 0

    for identity in identities:
        is_repeat = _advance_recent_model(recent, identity, window)
        counted += int(not is_repeat)
        record_proxy_sample(
            observations,
            {
                proxy_notes.PROXY_ID_VARIABLE: identity,
                proxy_notes.PROXY_MS_VARIABLE: "7",
            },
        )
        assert observations.summary.count == counted, identities


@given(
    samples=st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=proxy_notes.MAX_PROXY_MS),
            st.sampled_from(tuple(sorted(compiler_resolution.RESOLUTION_FAILURES))),
        ),
        min_size=1,
        max_size=100,
    )
)
def test_summary_counters_saturate_and_maxima_never_decrease(
    samples: list[tuple[int, str]],
) -> None:
    """Generated samples preserve every published counter and maximum bound."""
    observations = proxy_observation.ProxyObservations(counter_ceiling=MAX_COUNTER)
    observations.summary.count = metrics_schema.MAX_COUNTER - 1
    observations.summary.total_ms = metrics_schema.MAX_COUNTER - 1
    observations.summary.failures = dict.fromkeys(
        compiler_resolution.RESOLUTION_FAILURES, metrics_schema.MAX_COUNTER - 1
    )
    previous_max = observations.summary.max_ms

    for elapsed, reason in samples:
        record_proxy_sample(
            observations,
            {
                proxy_notes.PROXY_MS_VARIABLE: str(elapsed),
                compiler_resolution.UNRESOLVED_VARIABLE: reason,
            },
        )
        summary = observations.summary
        assert 0 <= summary.count <= metrics_schema.MAX_COUNTER, summary
        assert 0 <= summary.total_ms <= metrics_schema.MAX_COUNTER, summary
        assert all(
            0 <= count <= metrics_schema.MAX_COUNTER
            for count in summary.failures.values()
        ), summary.failures
        assert previous_max <= summary.max_ms <= proxy_notes.MAX_PROXY_MS, summary
        assert summary.max_ms == max(previous_max, elapsed), summary
        previous_max = summary.max_ms


@given(
    elapsed=st.integers(min_value=0, max_value=proxy_notes.MAX_PROXY_MS),
    headroom=st.integers(min_value=0, max_value=256),
)
def test_frame_fallback_drops_only_optional_notes_without_mutating_request(
    elapsed: int, headroom: int
) -> None:
    """Either full telemetry fits or a reduced copy preserves the request."""
    request = compile_request()
    request.env[proxy_notes.PROXY_ID_VARIABLE] = "a" * 32
    request.env[proxy_notes.PROXY_MS_VARIABLE] = str(elapsed)
    original = dc.replace(request, env=dict(request.env))
    base_env = {
        key: value
        for key, value in request.env.items()
        if key
        not in {
            proxy_notes.PROXY_ID_VARIABLE,
            proxy_notes.PROXY_MS_VARIABLE,
        }
    }
    base_request = dc.replace(request, env=base_env)
    base_size = len(encode_request(base_request)[4:])
    full_size = len(encode_request(request)[4:])
    limit = min(full_size, base_size + headroom)
    with mock.patch.object(frame_payload, "MAX_FRAME_BYTES", limit):
        frame = encode_compile_request(request)
        decoded = decode_request(frame[4:])

        if full_size <= limit:
            assert decoded == original, "fitting proxy notes stay on the wire"
        else:
            assert decoded == base_request, "only optional proxy notes are dropped"
        assert request == original, "encoding leaves the caller's request unchanged"
