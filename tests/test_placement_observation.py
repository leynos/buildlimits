"""Check placement trace closure and stop precedence through explicit callbacks.

placement_observation wraps the placement workflow without admission authority.
The probe below records the supplied ports, independently of tracing transport.
"""

import dataclasses as dc
import itertools

import pytest

from buildlimits import placement_observation

_MODES = ("none", "graceful", "immediate")


@dc.dataclass(slots=True)
class Observation:
    """Record the placement, trace and stop ports with a scripted action result."""

    modes: tuple[str, str]
    result: tuple[str, str, str] = ("admitted", "none", "none")
    error: OSError | None = None
    should_trace: bool = True
    events: list[tuple[str, object]] = dc.field(default_factory=list)
    _mode_index: int = 0

    def start(self, operation: str) -> Observation | None:
        """Record the requested span and optionally decline tracing."""
        self.events.append(("start", operation))
        return self if self.should_trace else None

    def stop_mode(self) -> str:
        """Record the next independent stop observation."""
        mode = self.modes[self._mode_index]
        self._mode_index += 1
        self.events.append(("stop", mode))
        return mode

    def action(self) -> tuple[str, str, str]:
        """Run once, preserving a supplied placement failure."""
        self.events.append(("action", None))
        if self.error is not None:
            raise self.error
        return self.result

    def finish(self, *, outcome: str, failure_category: str, stop_mode: str) -> None:
        """Record the completed diagnostic without taking lifecycle authority."""
        self.events.append(("finish", (outcome, failure_category, stop_mode)))


def _strongest(modes: tuple[str, ...]) -> str:
    """Prefer an immediate stop, then graceful, regardless of observation order."""
    for mode in ("immediate", "graceful"):
        if mode in modes:
            return mode
    return "none"


@pytest.mark.parametrize(
    "result",
    [
        ("admitted", "none", "none"),
        ("launch_failed", "scope_placement", "graceful"),
        ("requester_gone", "requester_unavailable", "immediate"),
        ("restarting", "scope_placement", "graceful"),
    ],
)
def test_result_is_recorded_after_both_stop_observations(
    result: tuple[str, str, str],
) -> None:
    """A returned placement result closes exactly once after the final stop read."""
    probe = Observation(("none", "none"), result=result)
    placement_observation.observe(probe.action, probe.start, probe.stop_mode)
    expected = [
        ("start", "scope_placement"),
        ("stop", "none"),
        ("action", None),
        ("stop", "none"),
        ("finish", result),
    ]
    assert probe.events == expected, (
        "the trace encloses the action and preserves its complete returned result"
    )


@pytest.mark.parametrize(
    ("before", "observed", "after"), list(itertools.product(_MODES, repeat=3))
)
def test_strongest_stop_survives_every_observation_order(
    before: str, observed: str, after: str
) -> None:
    """A stronger stop cannot be weakened by either later observation."""
    probe = Observation((before, after), result=("admitted", "none", observed))
    placement_observation.observe(probe.action, probe.start, probe.stop_mode)
    assert probe.events[-1] == (
        "finish",
        ("admitted", "none", _strongest((before, observed, after))),
    ), "immediate always takes priority over graceful and no stop"


@pytest.mark.parametrize(("before", "after"), list(itertools.product(_MODES, repeat=2)))
def test_action_failure_finishes_before_the_original_error_escapes(
    before: str, after: str
) -> None:
    """Exceptional placement closes once and keeps the original exception chain."""
    failure = OSError("private placement failure")
    cause = ValueError("private cause")
    failure.__cause__ = cause
    probe = Observation((before, after), error=failure)
    with pytest.raises(OSError, match="private placement failure") as caught:
        placement_observation.observe(probe.action, probe.start, probe.stop_mode)
    assert caught.value is failure and caught.value.__cause__ is cause, (
        "preserve failure and cause"
    )
    expected = [
        ("start", "scope_placement"),
        ("stop", before),
        ("action", None),
        ("stop", after),
        ("finish", ("failed", "internal_error", _strongest((before, after)))),
    ]
    assert probe.events == expected, (
        "failure still closes the span after observing the strongest pending stop"
    )


@pytest.mark.parametrize("has_factory", [False, True])
def test_unavailable_tracing_does_not_skip_the_action(*, has_factory: bool) -> None:
    """An absent factory or declined span leaves placement and stop reads intact."""
    probe = Observation(("none", "graceful"), should_trace=False)
    placement_observation.observe(
        probe.action, probe.start if has_factory else None, probe.stop_mode
    )
    expected = [("start", "scope_placement")] if has_factory else []
    assert probe.events == [
        *expected,
        ("stop", "none"),
        ("action", None),
        ("stop", "graceful"),
    ], "a missing span cannot suppress or repeat placement"
