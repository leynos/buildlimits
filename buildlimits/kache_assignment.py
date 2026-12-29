"""Bounded one-to-one assignment for kache events and admitted requests.

The join builds a small bipartite graph whose left side is candidate events and
whose right side is requests that could have written them. This module checks
whether every event can be assigned a distinct owner without recursion or
unbounded work (ADR 014 D9).
"""

import dataclasses as dc
import typing as typ
from pathlib import PurePosixPath

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.kache_join import AdmittedRequest, KacheEvent

MAX_ASSIGNMENT_WORK = 4_194_304
"""Maximum candidate/owner edge visits in one join.

The ceiling is the product of EventTail's 4096-event buffer and KacheLabels'
1024-request soft retention limit. Live requests can exceed that soft limit;
the fixed ceiling keeps a single join bounded and makes it fail closed when it
does.
"""

_MISS_RESULT = "miss"


def _overlaps(first: AdmittedRequest, second: AdmittedRequest, slack: float) -> bool:
    """Say whether the requests' widened event windows intersect.

    Each request's event window extends one slack interval before its start and
    after its end. Two windows can therefore intersect when their unexpanded
    lifetimes have a gap of up to two slack intervals.

    Returns
    -------
    bool
        Whether the requests can observe a common candidate event.
    """
    first_end = float("inf") if first.ended is None else first.ended
    second_end = float("inf") if second.ended is None else second.ended
    return (
        first.started - slack <= second_end + slack
        and second.started - slack <= first_end + slack
    )


def _directory_of(path: str) -> str:
    """Return the directory part of a rebuilt output path.

    Returns
    -------
    str
        The normalized parent directory.
    """
    return str(PurePosixPath(path).parent)


def is_ours(request: AdmittedRequest, event: KacheEvent) -> bool:
    """Say whether a miss rebuilt files in this request's output directory.

    Returns
    -------
    bool
        ``True`` for a matching path or a request with an unknown directory.
    """
    return not request.out_dir or any(
        _directory_of(path) == request.out_dir for path in event.out_paths
    )


def _event_identity_matches(request: AdmittedRequest, event: KacheEvent) -> bool:
    """Say whether the event's identity fields fit the request.

    Returns
    -------
    bool
        ``True`` when the crate name and any miss paths are compatible.
    """
    name_matches = (
        not event.crate_name
        or not request.crate_name
        or event.crate_name == request.crate_name
    )
    directory_matches = (
        event.result != _MISS_RESULT or not event.out_paths or is_ours(request, event)
    )
    return name_matches and directory_matches


def _could_own_peer_event(
    peer: AdmittedRequest, event: KacheEvent, slack: float
) -> bool:
    """Say whether an unresolved peer could still own an unclaimed event.

    Returns
    -------
    bool
        Whether the peer's name, time and miss paths fit the event.
    """
    if peer.ended is not None and not peer.is_awaiting:
        return False
    end = float("inf") if peer.ended is None else peer.ended
    time_matches = peer.started - slack <= event.at <= end + slack
    return time_matches and _event_identity_matches(peer, event)


def _peer_can_own_event(
    request: AdmittedRequest,
    peer: AdmittedRequest,
    event: KacheEvent,
    slack: float,
) -> bool:
    """Say whether a peer can own one candidate event.

    Returns
    -------
    bool
        Whether the peer overlaps and can contain the event.
    """
    return _overlaps(request, peer, slack) and _could_own_peer_event(peer, event, slack)


def _owners_for_event(
    request: AdmittedRequest,
    peers: cabc.Sequence[AdmittedRequest],
    event: KacheEvent,
    slack: float,
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Return all owners for an event and the subset that are peer indices.

    Returns
    -------
    tuple[tuple[int, ...], tuple[int, ...]]
        Candidate owners including index zero for this request, then the peers.
    """
    peer_indices = tuple(
        index
        for index, peer in enumerate(peers, start=1)
        if _peer_can_own_event(request, peer, event, slack)
    )
    self_owner = (0,) if _event_identity_matches(request, event) else ()
    return self_owner + peer_indices, peer_indices


def candidate_owners(
    request: AdmittedRequest,
    peers: cabc.Sequence[AdmittedRequest],
    window: cabc.Sequence[KacheEvent],
    slack: float,
) -> tuple[list[tuple[int, ...]], set[int], int] | None:
    """Build eligible owners per event within the join's edge budget.

    Returns
    -------
    tuple[list[tuple[int, ...]], set[int], int] | None
        The owner graph, its possible peer owners and the work used, or
        ``None`` when the graph exceeds the budget or has an unowned event.

    Examples
    --------
    >>> from buildlimits.kache_join import AdmittedRequest, KacheEvent
    >>> request = AdmittedRequest("g", "c", "/out", 10.0, 12.0)
    >>> event = KacheEvent("c", "local_hit", 11.0, (), None)
    >>> candidate_owners(request, (), (event,), 1.0)
    ([(0,)], set(), 0)
    """
    if len(window) > len(peers) + 1:
        return None
    work = len(window) * len(peers)
    if work > MAX_ASSIGNMENT_WORK:
        return None
    graph: list[tuple[int, ...]] = []
    possible_peers: set[int] = set()
    for event in window:
        owners, peer_indices = _owners_for_event(request, peers, event, slack)
        if not owners:
            return None
        graph.append(owners)
        possible_peers.update(peer_indices)
    return graph, possible_peers, work


@dc.dataclass(slots=True)
class _AssignmentSearch:
    """Mutable BFS state for one iterative augmenting-path search."""

    root: int
    candidate_owners: cabc.Sequence[cabc.Sequence[int]]
    owner_to_event: dict[int, int]
    event_to_owner: dict[int, int]
    work_limit: int
    queue: list[int] = dc.field(init=False)
    queued_events: set[int] = dc.field(init=False)
    event_parent_owner: dict[int, int] = dc.field(init=False)
    owner_parent_event: dict[int, int] = dc.field(init=False)
    free_owner: int | None = None
    work: int = 0

    def __post_init__(self) -> None:
        """Seed the alternating-path search with its unmatched event."""
        self.queue = [self.root]
        self.queued_events = {self.root}
        self.event_parent_owner = {}
        self.owner_parent_event = {}

    def expand_event(self, event_index: int) -> bool:
        """Visit eligible owners and queue events already matched to them.

        Returns
        -------
        bool
            Whether an unmatched owner was found.
        """
        for owner in self.candidate_owners[event_index]:
            self.work += 1
            if self.work > self.work_limit:
                return False
            if owner in self.owner_parent_event:
                continue
            self.owner_parent_event[owner] = event_index
            matched_event = self.owner_to_event.get(owner)
            if matched_event is None:
                self.free_owner = owner
                return True
            if matched_event not in self.queued_events:
                self.queued_events.add(matched_event)
                self.event_parent_owner[matched_event] = owner
                self.queue.append(matched_event)
        return False

    def find(self) -> bool:
        """Search for one free owner while staying inside the work limit.

        Returns
        -------
        bool
            Whether the search found an unmatched owner within its budget.
        """
        queue_position = 0
        while queue_position < len(self.queue) and self.free_owner is None:
            event_index = self.queue[queue_position]
            queue_position += 1
            self.expand_event(event_index)
            if self.work > self.work_limit:
                return False
        return self.free_owner is not None

    def apply(self) -> None:
        """Flip the found path so every event keeps one distinct owner."""
        owner = self.free_owner
        while owner is not None:
            event_index = self.owner_parent_event[owner]
            previous_owner = self.event_to_owner.get(event_index)
            self.event_to_owner[event_index] = owner
            self.owner_to_event[owner] = event_index
            if previous_owner is None:
                return
            owner = self.event_parent_owner[event_index]


def has_one_to_one_assignment(
    candidate_owners: cabc.Sequence[cabc.Sequence[int]], work_limit: int
) -> bool:
    """Check whether distinct owners can account for every candidate event.

    The search uses iterative augmenting paths so a full event buffer cannot
    exhaust Python's call stack. It stops at ``work_limit`` edge visits and
    fails closed when the graph needs more work.

    Returns
    -------
    bool
        Whether every event has a distinct possible owner within the budget.

    Examples
    --------
    >>> has_one_to_one_assignment(((0, 1), (0,)), 100)
    True
    >>> has_one_to_one_assignment(((0,), (0,)), 100)
    False
    """
    owner_to_event: dict[int, int] = {}
    event_to_owner: dict[int, int] = {}
    work = 0
    for root in range(len(candidate_owners)):
        search = _AssignmentSearch(
            root,
            candidate_owners,
            owner_to_event,
            event_to_owner,
            work_limit - work,
        )
        if not search.find():
            return False
        search.apply()
        work += search.work
    return True
