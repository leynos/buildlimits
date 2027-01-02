"""Closing the recorder's resources says what it could not hand over."""

import typing as typ

import pytest
from outcome_shell_test_support import FakeWriter

from buildlimits.nonblocking_child import ChildReaper
from buildlimits.outcome_ports import StoreResult
from buildlimits.outcome_resources import OutcomeResources
from buildlimits.timing import Clock

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class _Writer(FakeWriter):
    """Hand over fixed results, stopping or not as told."""

    def __init__(self, results: tuple[StoreResult, ...], *, stops: bool) -> None:
        """Hold what the drain will return."""
        super().__init__()
        self._held = results
        self._stops = stops

    def take_results(self) -> tuple[StoreResult, ...]:
        """Drain the held results, once."""
        held, self._held = self._held, ()
        return held

    def close(self, timeout: float) -> bool:
        """Report the configured ending."""
        del timeout
        return self._stops


def test_a_result_that_cannot_be_taken_is_reported_and_the_rest_are_taken() -> None:
    """One warning counts the failures; no later result is lost to them."""
    results = tuple(
        StoreResult(operation, "none", 0, 0)
        for operation in ("load", "append", "compact", "seal")
    )
    taken: list[str] = []
    warnings: list[str] = []

    def take(result: StoreResult) -> None:
        """Refuse two of the four."""
        if result.operation in {"load", "compact"}:
            msg = "cannot publish"
            raise OSError(msg)
        taken.append(result.operation)

    resources = OutcomeResources(
        ChildReaper(),
        _Writer(results, stops=True),
        lambda: 0.0,
        warn=warnings.append,
    )

    closed = resources.close(1.0, take)

    assert (closed.stopped, closed.drained) == (True, True), "stopped and read"
    assert taken == ["append", "seal"], "the rest were still taken"
    assert warnings == [
        "cache outcomes: 2 store result(s) could not be reported at shutdown"
    ], "one bounded warning"


def test_a_writer_that_does_not_stop_is_reported_as_such() -> None:
    """The caller records the timeout; nothing is warned about the results."""
    warnings: list[str] = []
    resources = OutcomeResources(
        ChildReaper(), _Writer((), stops=False), lambda: 0.0, warn=warnings.append
    )

    closed = resources.close(0.0, lambda _result: None)

    assert (closed.stopped, closed.drained) == (False, True), "the writer is stuck"
    assert not warnings, "no result failed"


class _UnreadableWriter(_Writer):
    """Fail the drain after handing over the results it holds."""

    def take_results(self) -> tuple[StoreResult, ...]:
        """Give a drain that yields the held results, then fails."""
        held = super().take_results()

        def failing() -> cabc.Generator[StoreResult]:
            """Hand over what was read before the failure."""
            yield from held
            msg = "cannot read the results"
            raise OSError(msg)

        # Lazy, so that some results are read before the failure.
        return typ.cast("tuple[StoreResult, ...]", failing())


@pytest.mark.parametrize("stops", [True, False], ids=["stopped", "stuck"])
@pytest.mark.parametrize("held", [0, 2], ids=["nothing-read", "some-read"])
def test_a_drain_that_fails_is_warned_once_and_returned(
    held: int, *, stops: bool
) -> None:
    """What was read is taken, and the rest is said to be missing."""
    results = tuple(StoreResult("append", "none", 1, 0) for _ in range(held))
    taken: list[StoreResult] = []
    warnings: list[str] = []
    resources = OutcomeResources(
        ChildReaper(),
        _UnreadableWriter(results, stops=stops),
        lambda: 0.0,
        warn=warnings.append,
    )

    closed = resources.close(1.0, taken.append)

    assert (closed.stopped, closed.drained) == (stops, False), "both facts are told"
    assert taken == list(results), "what was read before the failure is taken"
    assert warnings == [
        "cache outcomes: not every store result could be read at shutdown"
    ], "one bounded warning"


class _StuckReaper:
    """A reaper holding one helper that never exits."""

    active_count = 1

    def poll(self, now: float) -> None:
        """Leave the helper where it is."""


def test_the_close_bound_is_kept_on_the_injected_timer() -> None:
    """The wait ends when the timer says so, and no test second is slept."""
    now = [0.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        """Advance the fake timer instead of waiting."""
        slept.append(seconds)
        now[0] += seconds

    resources = OutcomeResources(
        typ.cast("ChildReaper", _StuckReaper()),
        _Writer((), stops=True),
        lambda: 0.0,
        timer=Clock(now=lambda: now[0], sleep=sleep),
    )

    resources.close(0.05, lambda _result: None)

    assert sum(slept) == pytest.approx(0.05), "waited for the bound and no longer"
