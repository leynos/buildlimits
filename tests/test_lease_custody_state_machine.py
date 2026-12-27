"""Generate RFC 0004 lease transitions and check the cleanup interlock."""

import enum
from operator import attrgetter

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from hypothesis.strategies import sampled_from


class LeasePhase(enum.StrEnum):
    """The lifecycle milestones that carry distinct cleanup obligations."""

    QUEUED = "queued"
    ARMED = "armed"
    POPULATED = "populated"
    DRAINED = "drained"
    FENCED = "fenced"
    RELEASED = "released"


def _can_arm(state: LeaseCustodyLifecycle) -> bool:
    """Whether every original participant can establish strict custody."""
    return (
        state.phase is LeasePhase.QUEUED
        and state.control_open
        and state.supervisor_alive
        and state.adapter_alive
        and state.custodian_alive
        and state.custodian_attached
    )


def _can_release_barrier(state: LeaseCustodyLifecycle) -> bool:
    """Whether the exact arm acknowledgement permits compiler execution."""
    return (
        state.phase is LeasePhase.ARMED
        and state.acknowledged
        and state.supervisor_alive
        and state.adapter_alive
    )


def _is_queued(state: LeaseCustodyLifecycle) -> bool:
    """Whether the one-shot handoff has not entered an armed scope."""
    return state.phase is LeasePhase.QUEUED


def _can_lose_acknowledgement(state: LeaseCustodyLifecycle) -> bool:
    """Whether an arm reply can be lost after the producer fenced the scope."""
    return state.phase is LeasePhase.ARMED and state.acknowledged


def _scope_is_populated(state: LeaseCustodyLifecycle) -> bool:
    """Whether the pinned original scope may still contain the held child."""
    return (
        state.phase in {LeasePhase.ARMED, LeasePhase.POPULATED, LeasePhase.FENCED}
        and state.scope_populated
    )


def _is_custodian_dead(state: LeaseCustodyLifecycle) -> bool:
    """Whether a fresh custodian can appear without the original attachment."""
    return not state.custodian_alive


def _can_retire_after_drain(state: LeaseCustodyLifecycle) -> bool:
    """Whether the live original custodian has proved drain with a fence held."""
    return (
        state.phase is LeasePhase.DRAINED
        and state.custodian_alive
        and state.custodian_attached
        and state.fence_exists
        and state.drain_verified
    )


def _can_recover_fence(state: LeaseCustodyLifecycle) -> bool:
    """Whether manual recovery has an explicit verified-drain basis."""
    return state.fence_exists and state.drain_verified


def _can_finish_cleanup(state: LeaseCustodyLifecycle) -> bool:
    """Whether the custodian or operator may retire a drained lease."""
    return _can_retire_after_drain(state) or _can_recover_fence(state)


class LeaseCustodyLifecycle(RuleBasedStateMachine):
    """Exercise holder death, acknowledgement and verified-drain orderings.

    The model separates the kernel lock from the producer's durable fence.
    Custodian death can drop the former while the latter still blocks cleanup.
    """

    def __init__(self) -> None:
        """Start queued with the producer's original lock still held."""
        super().__init__()
        self.phase = LeasePhase.QUEUED
        self.supervisor_alive = True
        self.adapter_alive = True
        self.custodian_alive = True
        self.custodian_attached = True
        self.control_open = True
        self.acknowledged = False
        self.compiler_started = False
        self.scope_populated = False
        self.drain_verified = False
        self.drain_evidence: str | None = None
        self.prearm_failure: str | None = None
        self.kernel_lock_held = True
        self.fence_exists = False
        self.released = False

    def _abort_before_arm(self) -> None:
        """End a refused one-shot request before a scope can start work."""
        self.control_open = False
        self._mark_released()

    def _verify_drain(self, evidence: str) -> None:
        """Record the exact evidence that the pinned scope is empty."""
        self.scope_populated = False
        self.drain_verified = True
        self.drain_evidence = evidence
        self.phase = LeasePhase.DRAINED

    def _release_after_drain(self) -> None:
        """Retire the fence only after a verified drain proof."""
        self.fence_exists = False
        self._mark_released()

    def _mark_released(self) -> None:
        """Record the shared terminal effects of a lease release."""
        self.kernel_lock_held = False
        self.released = True
        self.phase = LeasePhase.RELEASED

    @precondition(_can_arm)
    @rule()
    def custodian_arms_and_acknowledges(self) -> None:
        """Fence the exact populated scope before returning ``armed``."""
        self.fence_exists = True
        self.scope_populated = True
        self.acknowledged = True
        self.phase = LeasePhase.ARMED

    @precondition(_can_release_barrier)
    @rule()
    def supervisor_releases_the_barrier(self) -> None:
        """Start compiler work only after the exact arm acknowledgement."""
        self.compiler_started = True
        self.phase = LeasePhase.POPULATED

    @rule(alive=st.booleans())
    def supervisor_liveness_changes(self, alive: bool) -> None:
        """Allow supervisor death and restart without changing custody."""
        self.supervisor_alive = alive

    @precondition(attrgetter("adapter_alive"))
    @rule()
    def adapter_dies(self) -> None:
        """Lose the adapter without treating process death as scope drain."""
        self.adapter_alive = False

    @rule()
    def supervisor_and_adapter_die_together(self) -> None:
        """Model both Buildlimits holders disappearing in one ordering step."""
        self.supervisor_alive = False
        self.adapter_alive = False

    @precondition(_is_queued)
    @rule(failure=sampled_from(("channel_closed", "ack_refused", "ack_timeout")))
    def prearm_failure_releases_the_offer(self, failure: str) -> None:
        """End any pre-arm failure without starting work or retaining a lease."""
        self.prearm_failure = failure
        self._abort_before_arm()

    @precondition(_can_lose_acknowledgement)
    @rule()
    def acknowledgement_is_lost_after_arming(self) -> None:
        """Lose the reply after arming and keep the fence through child drain."""
        self.acknowledged = False

    @precondition(_scope_is_populated)
    @rule(evidence=sampled_from(("empty_reading", "scope_removed")))
    def original_scope_drain_is_verified(self, evidence: str) -> None:
        """Only an empty reading or scope removal permits cleanup."""
        self._verify_drain(evidence)
        if not self.custodian_attached:
            self.phase = LeasePhase.FENCED

    @precondition(attrgetter("custodian_alive"))
    @rule()
    def custodian_dies(self) -> None:
        """Drop its kernel lock while leaving every durable fence untouched."""
        self.custodian_alive = False
        self.custodian_attached = False
        self.kernel_lock_held = False
        if self.phase is LeasePhase.QUEUED:
            self.control_open = False
            self.released = True
            self.phase = LeasePhase.RELEASED
        elif self.fence_exists:
            self.phase = LeasePhase.FENCED

    @precondition(_is_custodian_dead)
    @rule()
    def custodian_restarts_without_reattachment(self) -> None:
        """Restart a custodian without adopting or retiring the old fence."""
        self.custodian_alive = True

    @precondition(_can_finish_cleanup)
    @rule()
    def cleanup_retires_after_verified_drain(self) -> None:
        """Custodian or operator retires only after the drain proof."""
        self._release_after_drain()

    @invariant()
    def cleanup_never_opens_while_populated_or_fenced(self) -> None:
        """Keep cleanup blocked while the original scope or fence remains."""
        assert not self.scope_populated or self.fence_exists, (
            "a populated scope always has its cleanup fence"
        )
        assert not self.released or not self.scope_populated, (
            "release never precedes verified scope drain"
        )
        assert not self.released or not self.fence_exists, (
            "a retained fence means cleanup remains blocked"
        )
        if self.drain_verified:
            assert self.drain_evidence in {"empty_reading", "scope_removed"}, (
                "drain records an authoritative proof source"
            )
        if self.prearm_failure is not None:
            assert self.released and not self.compiler_started, (
                "a pre-arm failure releases without starting compiler work"
            )

    @invariant()
    def work_and_release_follow_the_acknowledgement_boundary(self) -> None:
        """Work starts after arming, and active-work release needs proof."""
        if self.compiler_started:
            assert self.phase in {
                LeasePhase.POPULATED,
                LeasePhase.DRAINED,
                LeasePhase.FENCED,
                LeasePhase.RELEASED,
            }, "compiler work has an armed lifecycle"
        if self.released and self.compiler_started:
            assert self.drain_verified, "started work is released only after drain"
        if self.released and not self.compiler_started:
            assert not self.fence_exists, "pre-arm refusal retains no fence"
            assert not self.kernel_lock_held, "pre-arm refusal retains no lock"


TestLeaseCustodyLifecycle = LeaseCustodyLifecycle.TestCase
TestLeaseCustodyLifecycle.settings = settings(
    max_examples=50,
    stateful_step_count=20,
    deadline=None,
    database=None,
)
