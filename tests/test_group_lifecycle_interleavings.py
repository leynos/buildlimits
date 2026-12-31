"""Generate cross-layer ownership histories with the existing lifecycle harness.

Lifecycle and Control drive production admission, placement, recovery and drain
policy. The oracle tracks observed completion facts and the one original token;
it does not duplicate admission's ledger or detached-cache release policy.
"""

import collections.abc as cabc
import dataclasses as dc
import errno
import functools as ft

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from test_group_control_sequence import Control, Lifecycle, Receipt, _launched

from buildlimits import group_recovery
from buildlimits.effects import Exit
from buildlimits.group_control import Population


@dc.dataclass(frozen=True, slots=True)
class Scenario:
    """One initial launch outcome and independently observed leader ending."""

    failure: str
    cached: bool
    signalled: bool


class ProbeControl(Control):
    """Reuse the owner while modelling probe errors and an empty scope registry."""

    read_error: OSError | None = None
    should_fail_release = False

    def observe_population(self, group_id: str) -> Population:
        """Propagate an injected read failure without inventing empty evidence."""
        if self.read_error is not None:
            raise self.read_error
        return super().observe_population(group_id)

    def signal_due_and_observe_empty(self, draining: cabc.Container[str]) -> list[str]:
        """Skip owners without a remaining scope."""
        if self.placed is None or self.removed:
            return []
        return super().signal_due_and_observe_empty(draining)

    def release(self, running: Receipt) -> bool:
        """Consume a failed release the way the real owner abandons its child."""
        super().release(running)
        if self.should_fail_release:
            self.abandon_held(running)
            return False
        return True


class Run:
    """Drive valid observations with a small independent ownership oracle."""

    def __init__(self, scenario: Scenario) -> None:
        """Create a fresh harness without starting any process or systemd unit."""
        self.scenario = scenario
        self.control = ProbeControl()
        if scenario.failure == "place":
            self.control.placed = None
        self.control.should_fail_release = scenario.failure == "release"
        self.lifecycle = Lifecycle(self.control)
        self.cancelled = False
        self.leader_sent = False
        self.reaped = False
        self.cleaned = False

    @property
    def failed(self) -> bool:
        """Whether the initial held launch failed before a compiler could run."""
        return self.scenario.failure != "none"

    def cancel(self) -> None:
        """Repeat cancellation without granting authority to return a token."""
        self.lifecycle.apply(self.lifecycle.admission.cancel(1))
        if not self.failed and not self.cleaned:
            self.cancelled = True

    def exit(self) -> None:
        """Publish the physical leader exit once, separately from reaping it."""
        if self.failed or self.leader_sent:
            return
        receipt = self.control.placed
        assert isinstance(receipt, Receipt), "the released child retains its owner"
        ending = Exit(signal=9) if self.scenario.signalled else Exit(code=0)
        self.control.exits.append((receipt, ending))
        self.leader_sent = True

    def reap(self) -> None:
        """Consume queued exits through recovery before authorizing a drain probe."""
        pending = bool(self.control.exits)
        group_recovery.reap_leaders(
            self.control, self.lifecycle.admission, lambda _: None, self.lifecycle.apply
        )
        assert not self.control.exits, "reaping consumes each physical exit once"
        self.reaped = self.reaped or pending

    def probe(self, kind: str) -> None:
        """Offer live, empty or failed evidence independently of leader status."""
        self.control.observation = (
            Population.EMPTY if kind == "empty" else Population.POPULATED
        )
        self.control.read_error = (
            OSError(errno.EIO, "probe failed") if kind == "failed" else None
        )
        should_read = not self.failed and self.reaped and not self.cleaned
        if should_read and kind == "failed":
            with pytest.raises(OSError, match="probe failed") as caught:
                self.lifecycle.empty()
            assert caught.value is self.control.read_error, "propagate the probe error"
        else:
            self.lifecycle.empty()
        if should_read and kind == "empty":
            self.cleaned = True

    def close(self) -> None:
        """Request graceful shutdown without manufacturing completion evidence."""
        self.lifecycle.apply(self.lifecycle.admission.begin_closing())

    def retry(self) -> None:
        """Reconcile missed cancellation effects through the production boundary."""
        group_recovery.retry_termination(self.control, self.lifecycle.admission)

    def step(self, operation: str) -> None:
        """Interleave clock progress and one valid observation or control command."""
        self.control.now += 0.25
        handlers = {
            "cancel": self.cancel,
            "exit": self.exit,
            "reap": self.reap,
            "live": ft.partial(self.probe, "live"),
            "empty": ft.partial(self.probe, "empty"),
            "failed": ft.partial(self.probe, "failed"),
            "close": self.close,
            "retry": self.retry,
        }
        handlers[operation]()
        self.check()

    def check(self) -> None:
        """Assert the one token and each resource cleanup are accounted exactly once."""
        retained_server_work = self.scenario.cached and (
            self.cancelled or self.scenario.signalled
        )
        returned = self.failed or (self.cleaned and not retained_server_work)
        assert self.lifecycle.returned == ([b"a"] if returned else []), (
            "the original token returns once, only after failed launch or safe cleanup"
        )
        assert (
            self.lifecycle.admission.tokens_held() + len(self.lifecycle.returned) == 1
        ), "every interleaving conserves the original token"
        assert self.control.removed == (["g1"] if self.cleaned else []), (
            "verified cleanup consumes scope ownership exactly once"
        )
        assert len(self.lifecycle.endings) == int(self.cleaned), (
            "the caller receives one ending per completed cleanup"
        )
        abandoned = self.scenario.failure in {"reply", "release"}
        assert self.control.abandoned == (["g1"] if abandoned else []), (
            "only a placed but unreleased child needs one abandonment"
        )


@given(
    scenario=st.builds(
        Scenario,
        failure=st.sampled_from(["none", "place", "reply", "release"]),
        cached=st.booleans(),
        signalled=st.booleans(),
    ),
    history=st.lists(
        st.sampled_from([
            "cancel",
            "exit",
            "reap",
            "live",
            "empty",
            "failed",
            "close",
            "retry",
        ]),
        max_size=40,
    ),
)
@example(
    Scenario("none", False, False),
    [
        "empty",
        "cancel",
        "cancel",
        "exit",
        "failed",
        "reap",
        "failed",
        "live",
        "empty",
        "empty",
        "reap",
    ],
)
@example(
    Scenario("none", True, False),
    ["cancel", "exit", "reap", "empty", "cancel", "empty"],
)
@example(
    Scenario("place", False, False), ["cancel", "reap", "empty", "failed", "close"]
)
@example(Scenario("reply", False, False), ["empty", "cancel", "reap", "close"])
@example(Scenario("release", False, False), ["reap", "failed", "empty", "cancel"])
def test_generated_lifecycle_histories_preserve_single_ownership(
    scenario: Scenario, history: list[str]
) -> None:
    """Placement, cancellation, reaping and probes share one token/cleanup oracle."""
    run = Run(scenario)
    with _launched(
        run.lifecycle,
        run.control,
        cached=scenario.cached,
        connected=scenario.failure != "reply",
    ):
        run.check()
        for operation in history:
            run.step(operation)
        for operation in [
            "exit",
            "reap",
            "live",
            "empty",
            "empty",
            "cancel",
            "reap",
            "close",
        ]:
            run.step(operation)
        assert run.cleaned is (not run.failed), (
            "every released scope eventually cleans up"
        )
