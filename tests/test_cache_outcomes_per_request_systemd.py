"""Real-user-manager evidence for per-request cache-outcome labels (ADR 014)."""

import pytest
from cache_outcome_systemd_support import (  # ruff: ignore[typing-only-third-party-import] - pytest-bdd resolves step annotations at run time.
    OutcomeWorld,
)
from pytest_bdd import parsers, scenarios, then, when
from systemd_harness import systemd_user_marks

pytest_plugins = [
    "cache_outcome_systemd_support",
    "steps.cache_outcome_common_systemd_steps",
]

pytestmark = [
    *systemd_user_marks("needs a systemd user manager and busctl"),
    pytest.mark.timeout(180),
]

scenarios("features/cache_outcomes_per_request_on_systemd.feature")


@when("two labelled compiles run one after the other")
def _two_sequential(outcome_world: OutcomeWorld) -> None:
    """Finish each build before the next, so their order is the script's."""
    outcome_world.compile_in_sequence(("first", "second"), is_labelled=True)


@when("two labelled compiles run at the same time")
def _two_concurrent(outcome_world: OutcomeWorld) -> None:
    """Hold both requests live together, so the host is never quiet."""
    outcome_world.compile_together(("first", "second"), is_labelled=True)


def _assert_labelled(
    outcome_world: OutcomeWorld, results: tuple[str, ...], *, is_ordered: bool
) -> None:
    """Check each request's result, attribution and reason in the journal."""
    found = [
        (
            event["BUILD_LIMITS_CACHE_RESULT"],
            event["BUILD_LIMITS_OUTCOME_ATTRIBUTION"],
            event["BUILD_LIMITS_OUTCOME_REASON"],
        )
        for event in outcome_world.harness.read_metric_events("cache_outcome")
    ]
    expected = [(result, "request", "none") for result in results]
    if not is_ordered:
        found, expected = sorted(found), sorted(expected)
    assert found == expected, "each request is labelled from its own evidence"


@then(
    parsers.re(
        r"the journal has per-request cache_outcome (?P<kind>events|results) "
        r'"(?P<first>[^"]+)" (?:then|and) "(?P<second>[^"]+)"'
    )
)
def _labels(outcome_world: OutcomeWorld, kind: str, first: str, second: str) -> None:
    """Check the labels, in journal order for ``events`` and in any for ``results``."""
    _assert_labelled(outcome_world, (first, second), is_ordered=kind == "events")


@then(parsers.parse("build-limits-status counts {count:d} labelled outcomes"))
def _status_counts(outcome_world: OutcomeWorld, count: int) -> None:
    """Check the status snapshot reports the label rate's numerator."""
    section = outcome_world.harness.status()["cache_outcomes"]
    assert section["labelled"] == count, section
