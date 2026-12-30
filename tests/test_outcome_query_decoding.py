"""Generated transport and schema boundaries for sccache observations."""

import dataclasses as dc
import json

from hypothesis import given, settings
from hypothesis import strategies as st

import buildlimits.outcome_ports as ports
from buildlimits.nonblocking_child import ChildResult
from buildlimits.outcome_queries import SUPPORTED_SCCACHE_VERSIONS, _statistics_result

_COUNTERS = tuple(
    field.name for field in dc.fields(ports.StatsReading) if field.name != "version"
)
_CACHE_FIELDS = frozenset({"cache_hits", "cache_misses", "cache_errors"})
_INVALID = (
    st.none() | st.booleans() | st.integers(max_value=-1) | st.text() | st.floats()
)


@settings(max_examples=100)
@given(payload=st.binary())
def test_arbitrary_non_document_bytes_have_closed_failures(payload: bytes) -> None:
    """Distinguish a broken transport from a decoded non-document."""
    # The prefix rules out a valid document even for an arbitrary JSON suffix.
    result = ChildResult(output=b"private:" + payload, returncode=0, failure=None)
    try:
        payload.decode("utf-8")
    except UnicodeDecodeError:
        expected = ports.QueryFailure("read_error")
    else:
        expected = ports.ReadFailure("parse_error")
    assert _statistics_result(result) == expected, "raw client text must stay private"


@settings(max_examples=150)
@given(
    counters=st.fixed_dictionaries(dict.fromkeys(_COUNTERS, st.integers(min_value=0))),
    version=st.sampled_from(sorted(SUPPORTED_SCCACHE_VERSIONS)) | st.text(min_size=1),
    corruption=st.tuples(st.sampled_from(_COUNTERS), _INVALID),
    shape=st.sampled_from(("complete", "missing", "invalid")),
)
def test_only_complete_supported_statistics_cross_the_port(
    counters: dict[str, int],
    version: str,
    corruption: tuple[str, object],
    shape: str,
) -> None:
    """Vary the version independently of missing or ill-typed scalar and cache counts."""
    field, invalid = corruption
    stats: dict[str, object] = dict(counters)
    if shape == "invalid":
        stats[field] = invalid
    for name in _CACHE_FIELDS:
        stats[name] = {"counts": {"Rust": stats[name]}, "adv_counts": {"private": 1}}
    if shape == "missing":
        del stats[field]
    payload = json.dumps({"version": version, "stats": stats}).encode()
    result = ChildResult(output=payload, returncode=0, failure=None)
    if version not in SUPPORTED_SCCACHE_VERSIONS:
        expected = ports.ReadFailure("unsupported_version")
    elif shape != "complete":
        expected = ports.ReadFailure("parse_error")
    else:
        expected = ports.StatsReading(**counters, version=version)
    assert _statistics_result(result) == expected, "expose only validated domain values"
