"""Keep ranking failure metrics inside their closed, identifier-free schema."""

import typing as typ

import pytest
from conftest import RecordingSink

from buildlimits.compiler_resolution import RESOLUTION_FAILURES
from buildlimits.compiler_shim import ShimFailure
from buildlimits.metrics import Metrics
from buildlimits.metrics_schema import (
    SHIM_RANK_REASONS,
    VOCABULARIES,
)


def test_fallback_vocabulary_matches_the_composer_failure_domains() -> None:
    """The schema covers only reasons the ranking composer can produce."""
    expected = {
        "compiler_unsupported",
        "compiler_lookup_failed",
        "compiler_unresolved",
        *RESOLUTION_FAILURES,
        *typ.get_args(ShimFailure.__value__),
    }

    assert expected == SHIM_RANK_REASONS, "the failure domains stay in sync"


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("rank_report_operation", {"prepare", "primary", "reserve"}),
        ("rank_report_category", {"missing", "denied", "other"}),
    ],
)
def test_report_channel_vocabularies_are_closed(field: str, expected: set[str]) -> None:
    """The report channel exposes only its specified operations and categories."""
    assert VOCABULARIES[field] == expected, "keep diagnostic dimensions closed"


@pytest.mark.parametrize("reason", sorted(SHIM_RANK_REASONS))
def test_each_compiler_fallback_reason_is_accepted(reason: str) -> None:
    """Every actual resolution and shim failure has one accepted token."""
    sink = RecordingSink()

    assert Metrics(sink).emit(
        "shim_rank_fallback", shim_rank_reason=reason, shim_rank_fallbacks=1
    ), "a declared reason is measurable"

    (record,) = sink.of_event("shim_rank_fallback")
    assert record["BUILD_LIMITS_SHIM_RANK_REASON"] == reason, "reason retained"
    assert record["BUILD_LIMITS_SHIM_RANK_FALLBACKS"] == "1", "count retained"


@pytest.mark.parametrize("operation", ["prepare", "primary", "reserve"])
@pytest.mark.parametrize("category", ["missing", "denied", "other"])
def test_report_channel_failures_accept_only_bounded_dimensions(
    operation: str, category: str
) -> None:
    """Report failures preserve their operation, category and running count."""
    sink = RecordingSink()

    assert Metrics(sink).emit(
        "rank_report_failure",
        rank_report_operation=operation,
        rank_report_category=category,
        rank_report_failures=2,
    ), "declared dimensions are measurable"

    (record,) = sink.of_event("rank_report_failure")
    assert record["BUILD_LIMITS_RANK_REPORT_OPERATION"] == operation, (
        "preserve the failed operation"
    )
    assert record["BUILD_LIMITS_RANK_REPORT_CATEGORY"] == category, (
        "retain the bounded category"
    )
    assert record["BUILD_LIMITS_RANK_REPORT_FAILURES"] == "2", (
        "publish the running fault count"
    )


def test_unknown_or_free_form_failure_values_are_dropped_without_leaking() -> None:
    """Invalid values cannot turn bounded failure events into identifiers."""
    sink = RecordingSink()
    emitter = Metrics(sink)
    private_path = "/run/user/1000/private-report"
    private_error = f"permission denied at {private_path} for pid 12345"

    emitter.emit(
        "shim_rank_fallback",
        shim_rank_reason=private_error,
        shim_rank_fallbacks=1,
    )
    emitter.emit(
        "rank_report_failure",
        rank_report_operation=private_path,
        rank_report_category=private_error,
        rank_report_failures=1,
    )

    fallback, report = sink.records
    assert "BUILD_LIMITS_SHIM_RANK_REASON" not in fallback, "bad reason dropped"
    assert "BUILD_LIMITS_RANK_REPORT_OPERATION" not in report, "bad operation dropped"
    assert "BUILD_LIMITS_RANK_REPORT_CATEGORY" not in report, "bad category dropped"
    assert private_path not in str(sink.records), "paths and identifiers never escape"
    assert emitter.dropped_fields == 3, "each unrecognized field is rejected"
