"""Real-user-manager evidence for kache per-request outcome labels (ADR 014 D9)."""

import collections.abc as cabc

import pytest
from cache_outcome_systemd_support import LABEL_SYSTEMD_MARKS, OutcomeWorld
from pytest_bdd import parsers, scenarios, then, when

pytestmark = list(LABEL_SYSTEMD_MARKS)

pytest_plugins = ["steps.cache_outcome_common_systemd_steps"]

scenarios("features/cache_outcomes_kache_on_systemd.feature")


@pytest.fixture
def outcome_world() -> cabc.Iterator[OutcomeWorld]:
    """Give each scenario a supervisor composing with the fake kache."""
    world = OutcomeWorld(is_kache=True)
    try:
        yield world
    finally:
        world.close()


def _run(outcome_world: OutcomeWorld, result: str, count: int) -> None:
    """Run one build that makes the fake kache log ``result``."""
    outcome_world.compile(metadata=result, env={"FAKE_KACHE_RESULT": result})
    outcome_world.wait_for_outcomes(count)


@when(
    parsers.parse(
        'a kache build logging "{first}" and then one logging "{second}" run in turn'
    )
)
def _in_turn(outcome_world: OutcomeWorld, first: str, second: str) -> None:
    """Finish one build before the next, so their order is the script's."""
    _run(outcome_world, first, 1)
    _run(outcome_world, second, 2)


@when(parsers.parse('a kache build logging "{result}" runs'))
def _once(outcome_world: OutcomeWorld, result: str) -> None:
    """Run a single build."""
    _run(outcome_world, result, 1)


def _events(outcome_world: OutcomeWorld) -> list[dict[str, str]]:
    """Return the journal's cache outcomes in order."""
    return outcome_world.harness.read_metric_events("cache_outcome")


def _event_values(
    events: list[dict[str, str]], attribute: str
) -> list[tuple[str, str]]:
    """Select the result and one named attribute from each event row.

    Parameters
    ----------
    events : list[dict[str, str]]
        Cache-outcome journal rows in the order they were recorded.
    attribute : str
        The journal field to pair with each cache result.

    Returns
    -------
    list[tuple[str, str]]
        Ordered result and selected-field pairs.

    Examples
    --------
    >>> _event_values(
    ...     [{"BUILD_LIMITS_CACHE_RESULT": "hit", "reason": "matched"}],
    ...     "reason",
    ... )
    [('hit', 'matched')]
    """
    return [(event["BUILD_LIMITS_CACHE_RESULT"], event[attribute]) for event in events]


@then(
    parsers.parse(
        'the journal has kache cache_outcome results "{first}" then "{second}"'
    )
)
def _labels(outcome_world: OutcomeWorld, first: str, second: str) -> None:
    """Check each request carries its own label and the request attribution."""
    found = _event_values(_events(outcome_world), "BUILD_LIMITS_OUTCOME_ATTRIBUTION")
    assert found == [(first, "request"), (second, "request")], found


@then(
    parsers.parse(
        'the journal has an unattributed cache_outcome with reason "{reason}"'
    )
)
def _withheld(outcome_world: OutcomeWorld, reason: str) -> None:
    """Check the request was withheld under the closed reason."""
    found = _event_values(_events(outcome_world), "BUILD_LIMITS_OUTCOME_REASON")
    assert found == [("unattributed", reason)], found


@then(parsers.parse("build-limits-status counts {count:d} kache log events"))
def _status_evidence(outcome_world: OutcomeWorld, count: int) -> None:
    """Check the status exposes how many events the tail read."""
    evidence = outcome_world.harness.status()["cache_outcomes"]["label_evidence"]
    assert evidence["events"] == count, evidence
