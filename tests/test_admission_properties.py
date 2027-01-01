"""Generated admission interleavings conserve grants across permission changes."""

import collections.abc as cabc
import dataclasses as dc

from admission_drain_helpers import release_for
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
)

from buildlimits.admission import (
    Admission,
    CachePermission,
    Launch,
    NotifyFinished,
    Refuse,
    RequestToken,
    ReturnToken,
)
from buildlimits.effects import Exit


@dc.dataclass(slots=True)
class ModelGroup:
    """What the model knows about one admitted group."""

    request: int
    cached: bool
    token: bytes
    leader_alive: bool = True
    emptied: bool = False


class AdmissionMachine(RuleBasedStateMachine):
    """Drive admission with arbitrary interleavings and check its invariants.

    The model owns a pool of distinct tokens and a model sccache server. A
    running cached group is assumed to have a compilation in the server; one
    that ends abnormally leaves that compilation running as an orphan until
    the model finishes it. This is the worst case ADR 011 must cover.
    """

    CAPACITY = 3

    def __init__(self) -> None:
        """Create an empty model with a full token pool."""
        super().__init__()
        self.admission = Admission(cached=True)
        self.pool = [bytes([ord("a") + index]) for index in range(self.CAPACITY)]
        self.token_requested = False
        self.cache_permitted = True
        self.next_request = 1
        self.live_requests: set[int] = set()
        self.groups: dict[str, ModelGroup] = {}
        self.orphans = 0
        self.returned_after_empty: set[str] = set()
        self.launched_while_unhealthy = False

    def apply(self, effects: cabc.Sequence[object]) -> None:
        """Mirror effects into the model."""
        for effect in effects:
            match effect:
                case RequestToken():
                    self.token_requested = True
                case ReturnToken(token=token):
                    assert token not in self.pool, "a token was returned twice"
                    assert all(
                        group.emptied
                        for group in self.groups.values()
                        if group.token == token
                    ), "no occupied group may return its token"
                    self.pool.append(token)
                case Launch(request_id=request_id, group_id=group_id, cached=cached):
                    if not self.admission.healthy:
                        self.launched_while_unhealthy = True
                    assert not cached or self.cache_permitted, (
                        "delivery uses current permission"
                    )
                    self.groups[group_id] = ModelGroup(
                        request_id, cached, self.admission.groups[group_id].token
                    )
                case (
                    NotifyFinished(request_id=request_id)
                    | Refuse(request_id=request_id)
                ):
                    self.live_requests.discard(request_id)
                case _:
                    pass

    @rule(cacheable=st.booleans())
    def submit(self, *, cacheable: bool) -> None:
        """Submit a new request."""
        request_id = self.next_request
        self.next_request += 1
        self.live_requests.add(request_id)
        self.apply(self.admission.submit(request_id, cacheable=cacheable))

    @precondition(lambda self: self.token_requested and self.pool)
    @rule(permitted=st.booleans())
    def deliver_token(self, *, permitted: bool) -> None:
        """Supply a requested token from the pool."""
        self.token_requested = False
        self.cache_permitted = permitted
        self.apply(
            self.admission.token_arrived(
                self.pool.pop(0),
                cache_permitted=CachePermission.observed(allowed=permitted),
            )
        )

    @rule(permitted=st.booleans())
    def permission_changes(self, *, permitted: bool) -> None:
        """Change the shell observation while a pool read can be pending."""
        self.cache_permitted = permitted

    @precondition(lambda self: self.token_requested and self.pool)
    @rule()
    def deliver_observed_permission(self) -> None:
        """Use the latest shell sample, independently of request submission."""
        self.token_requested = False
        self.apply(
            self.admission.token_arrived(
                self.pool.pop(0),
                cache_permitted=CachePermission.observed(allowed=self.cache_permitted),
            )
        )

    @precondition(lambda self: self.token_requested and self.pool)
    @rule()
    def observation_fails(self) -> None:
        """Close admission and return the late grant when observation fails."""
        self.health_fails()
        self.token_requested = False
        self.apply(
            self.admission.token_arrived(
                self.pool.pop(0), cache_permitted=CachePermission.UNOBSERVED
            )
        )

    @rule()
    def stop(self) -> None:
        """Stop admission while preserving any pending grant obligation."""
        self.apply(self.admission.begin_closing())

    @rule(data=st.data(), by_signal=st.booleans())
    def leader_exits(self, data: st.DataObject, *, by_signal: bool) -> None:
        """End a running group's leader, normally or by a signal."""
        alive = sorted(gid for gid, group in self.groups.items() if group.leader_alive)
        if not alive:
            return
        group_id = data.draw(st.sampled_from(alive))
        group = self.groups[group_id]
        group.leader_alive = False
        abnormal = by_signal or self.admission.groups[group_id].cancelled
        if group.cached and abnormal:
            self.orphans += 1
        exit_ = Exit(signal=9) if by_signal else Exit(code=0)
        self.apply(self.admission.leader_exited(group_id, exit_))

    @rule(data=st.data())
    def scope_empties(self, data: st.DataObject) -> None:
        """Empty a drained group's scope."""
        ready = sorted(
            gid
            for gid, group in self.groups.items()
            if not group.leader_alive and not group.emptied
        )
        if not ready:
            return
        group_id = data.draw(st.sampled_from(ready))
        self.groups[group_id].emptied = True
        effects = self.admission.group_emptied(group_id)
        if any(isinstance(effect, ReturnToken) for effect in effects):
            self.returned_after_empty.add(group_id)
        self.apply(effects)

    @rule(data=st.data())
    def requester_disconnects(self, data: st.DataObject) -> None:
        """Disconnect a requester, queued or running."""
        if not self.live_requests:
            return
        request_id = data.draw(st.sampled_from(sorted(self.live_requests)))
        self.apply(self.admission.cancel(request_id))

    @precondition(lambda self: self.orphans > 0)
    @rule()
    def orphan_finishes(self) -> None:
        """Complete an orphaned server compilation."""
        self.orphans -= 1

    @rule()
    def server_polled(self) -> None:
        """Report the server's live compilations."""
        self.apply(release_for(self.admission, self.server_active()))

    @rule()
    def health_fails(self) -> None:
        """Fail the pool."""
        effects = self.admission.health_failed()
        assert not any(isinstance(effect, Launch) for effect in effects), (
            "health failure never creates a launch"
        )
        self.apply(effects)

    def server_active(self) -> int:
        """Compilations the model server is running."""
        running = sum(
            1 for group in self.groups.values() if group.cached and group.leader_alive
        )
        return running + self.orphans

    @invariant()
    def tokens_are_conserved(self) -> None:
        """Every token is in the pool or held by exactly one group."""
        held = [group.token for group in self.admission.groups.values()]
        assert len(set(held)) == len(held), "no token is held by two groups"
        assert not set(held) & set(self.pool), "a held token is not also in the pool"
        assert len(held) + len(self.pool) == self.CAPACITY, (
            "every token is either held or in the pool"
        )

    @invariant()
    def queued_requests_hold_nothing(self) -> None:
        """No waiting request has a group."""
        queued = set(self.admission.queue)
        holders = {group.request_id for group in self.admission.groups.values()}
        assert not queued & holders, "a waiting request never holds a group"
        assert set(self.admission.cacheable) == queued, (
            "only waiting requests have a cacheable entry"
        )

    @invariant()
    def tokens_return_only_after_emptiness(self) -> None:
        """Check that a token comes back only after its scope empties."""
        for group_id, group in self.groups.items():
            if group_id not in self.admission.groups:
                assert group.emptied, "a token returns only after its scope has emptied"

    @invariant()
    def server_work_is_covered_by_tokens(self) -> None:
        """Server compilations never exceed tokens held by cached groups."""
        assert self.server_active() <= self.admission.cached_tokens_held(), (
            "server compilations never outnumber tokens held by cached groups"
        )

    @invariant()
    def nothing_launches_while_unhealthy(self) -> None:
        """Check that an unhealthy supervisor never launches."""
        assert not self.launched_while_unhealthy, (
            "an unhealthy supervisor never launches"
        )


TestAdmissionMachine = AdmissionMachine.TestCase
TestAdmissionMachine.settings = settings(
    max_examples=300, stateful_step_count=60, deadline=None
)
