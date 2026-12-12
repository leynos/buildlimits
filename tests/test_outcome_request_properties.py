"""Generated request-launch lifecycles never reach the counter window (ADR 014 D5).

A request-labelled launch is labelled from its own evidence when its group
ends. Whatever else is running, in whatever order groups launch, end, end
again and stop, a request launch must stay out of the window, end a baseline
exactly once, produce exactly one label and leave the recorder's bookkeeping
in step with an independent model.
"""

import dataclasses as dc
import datetime as dt
import typing as typ

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from outcome_recorder_test_helpers import baseline_state
from outcome_test_helpers import cache_key, outcome_module

from buildlimits.outcome_recorder import Ended, Idle, Launched, Stopping, advance
from buildlimits.outcome_recorder_types import Disabled, LaunchPayload
from buildlimits.outcome_request_label import RequestEvidence

_OBSERVED = dt.datetime(2026, 10, 26, tzinfo=dt.UTC)
_EVIDENCE = (
    RequestEvidence(exit="ok", marker="probes_only"),
    RequestEvidence(exit="ok", marker="server_compile"),
    RequestEvidence(exit="failed", marker="server_compile"),
    RequestEvidence(exit="ok", marker="unreported"),
    None,
)


class RequestLaunchMachine(RuleBasedStateMachine):
    """Drive launches, endings and a stop against an independent live-set model."""

    def __init__(self) -> None:
        """Start an empty recorder with nothing launched."""
        super().__init__()
        self.state = Idle()
        self.now = 0.0
        self.serial = 0
        self.live_requests: set[str] = set()
        self.live_windows: set[str] = set()
        self.ended: set[str] = set()
        self.has_launched_request = False
        self.is_stopped = False

    def _launch(self, *, is_request: bool) -> None:
        """Admit one cached launch of the chosen kind."""
        self.serial += 1
        self.now += 0.1
        group = f"g{self.serial}"
        payload = LaunchPayload(
            cache_key(), "registry", "cacheable", is_request_labelled=is_request
        )
        self.state, _ = advance(self.state, Launched(group, True, payload, self.now))
        (self.live_requests if is_request else self.live_windows).add(group)
        self.has_launched_request |= is_request

    @precondition(lambda self: not self.is_stopped)
    @rule(is_request=st.booleans())
    def launch(self, is_request: bool) -> None:
        """Launch a request-labelled group, or one that falls back to the window."""
        self._launch(is_request=is_request)

    @precondition(lambda self: not self.is_stopped)
    @rule()
    def take_baseline(self) -> None:
        """Hold a statistics baseline, which any ending launch must invalidate."""
        idle = typ.cast("Idle", baseline_state(outcome_module("outcome_recorder")))
        progress = dc.replace(self.state.progress, baseline=idle.progress.baseline)
        self.state = dc.replace(self.state, progress=progress)

    @precondition(lambda self: not self.is_stopped and bool(self.live_requests))
    @rule(evidence=st.sampled_from(_EVIDENCE), index=st.integers(min_value=0))
    def end_request(self, evidence: RequestEvidence | None, index: int) -> None:
        """End one live request launch; it is labelled once and clears the baseline."""
        group = sorted(self.live_requests)[index % len(self.live_requests)]
        self.now += 0.1
        self.state, output = advance(
            self.state,
            Ended(group, True, self.now, _OBSERVED, evidence=evidence),
        )
        assert len(output.events) == 1, "a request group is labelled exactly once"
        assert self.state.progress.baseline is None, (
            "ending a launch clears the baseline"
        )
        self.live_requests.discard(group)
        self.ended.add(group)

    @precondition(lambda self: not self.is_stopped and bool(self.ended))
    @rule(index=st.integers(min_value=0))
    def end_again(self, index: int) -> None:
        """End an ended group again: nothing is emitted and nothing changes."""
        group = sorted(self.ended)[index % len(self.ended)]
        before = self.state
        self.state, output = advance(
            self.state, Ended(group, True, self.now + 0.1, _OBSERVED)
        )
        assert not output.events, "a duplicate end labels nothing"
        assert self.state == before, "a duplicate end changes nothing"

    @precondition(lambda self: not self.is_stopped)
    @rule()
    def stop(self) -> None:
        """Stop gracefully and account for every unfinished request launch."""
        self.state, output = advance(self.state, Stopping(self.now + 0.1, _OBSERVED))
        assert isinstance(self.state, Disabled), "a stop disables the recorder"
        assert len(output.events) >= len(self.live_requests), (
            "every unfinished request launch is accounted for"
        )
        self.is_stopped = True

    @precondition(lambda self: self.is_stopped)
    @rule()
    def rest_after_stop(self) -> None:
        """Do nothing once stopped, which keeps the machine live."""

    @invariant()
    def request_launches_never_enter_the_window(self) -> None:
        """No request group is ever held in the counter window."""
        windowed = {item.group_id for item in self.state.progress.window.entries}
        assert not windowed & (self.live_requests | self.ended), (
            "a request launch stays out of the window"
        )

    @invariant()
    def active_launches_match_the_model(self) -> None:
        """Check the recorder tracks exactly the request launches that have not ended."""
        if self.is_stopped:
            return
        active = {
            item.group_id
            for item in self.state.progress.active
            if item.payload.is_request_labelled and item.runtime_seconds is None
        }
        assert active == self.live_requests, "active request launches agree"
        assert self.state.progress.has_request_launches == self.has_launched_request, (
            "the flag records that a request launch was ever seen"
        )


TestRequestLaunchLifecycle = RequestLaunchMachine.TestCase
TestRequestLaunchLifecycle.settings = settings(
    max_examples=60, stateful_step_count=25, deadline=None
)
