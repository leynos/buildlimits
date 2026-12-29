"""Join admitted kache requests to kache's own event log (ADR 014 D9).

kache publishes one event per request in ``events.jsonl`` but gives a hit no
identity of its own: the event names a crate and a time, nothing that ties it
to the client that made it. The join checks event counts against admitted
requests. That count can establish ownership of an unnamed hit only when every
kache writer was admitted; an unadmitted writer could otherwise account for
the event. Anything uncertain is withheld under a closed reason, because a
label that could belong to another writer is worse than none.

The module is pure. The caller supplies the requests, the unclaimed events and
the slack, and receives a verdict and the events it consumed.
"""

import dataclasses as dc
import typing as typ

from buildlimits.kache_assignment import (
    MAX_ASSIGNMENT_WORK,
    has_one_to_one_assignment,
    is_ours,
)
from buildlimits.kache_assignment import candidate_owners as _candidate_owners

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.kache_values import EventKind, OutputDirectory
    from buildlimits.outcome_request_label import KacheVerdict as Verdict


@dc.dataclass(frozen=True, slots=True)
class KacheEvent:
    """The domain facts from one kache event that the join needs.

    Attributes
    ----------
    crate_name : str
        The reported crate name, or empty when the event did not name one.
    result : EventKind
        The closed domain classification ``hit``, ``miss`` or ``unmapped``.
    at : float
        When kache wrote the event, in seconds since the epoch.
    out_directories : tuple[OutputDirectory, ...]
        Normalized parent directories of reported rebuilt files. An empty
        tuple means the event reported no usable rebuilt paths.
    """

    crate_name: str
    result: EventKind
    at: float
    out_directories: tuple[OutputDirectory, ...] = ()


@dc.dataclass(frozen=True, slots=True)
class AdmittedRequest:
    """One kache request the supervisor admitted, with its lifetime.

    Attributes
    ----------
    group_id : str
        The admission group, which is the request's identity here.
    crate_name : str
        The ``--crate-name`` of the request, or empty for an unknown rival.
    out_dir : OutputDirectory | None
        The normalized request output directory, or None when unknown.
    started : float
        When the supervisor composed the request, in seconds since the epoch.
    ended : float | None
        When the group's scope emptied, or ``None`` while it is live.
    is_awaiting : bool
        Whether the request ended without an event of its own. A late event may
        still be its, so it stays a peer while another request's widened event
        window overlaps its own. Those windows can overlap across a gap of up to
        two slack intervals between request lifetimes.
    """

    group_id: str
    crate_name: str
    out_dir: OutputDirectory | None
    started: float
    ended: float | None
    is_awaiting: bool = False


@dc.dataclass(frozen=True, slots=True)
class Resolution:
    """What the join decided for one request.

    Attributes
    ----------
    verdict : Verdict
        The label, or the closed reason it is withheld.
    claimed : tuple[KacheEvent, ...]
        The events consumed, which no later request may take.
    is_awaiting : bool
        Whether a late event may still belong to this request.
    """

    verdict: Verdict
    claimed: tuple[KacheEvent, ...]
    is_awaiting: bool = False


def _in_window(request: AdmittedRequest, event: KacheEvent, slack: float) -> bool:
    """Say whether an event may name the request and is inside its time window.

    Returns
    -------
    bool
        ``True`` for an event with this crate name or no crate name in-window.
    """
    end = float("inf") if request.ended is None else request.ended
    return (
        event.crate_name in {"", request.crate_name}
        and request.started - slack <= event.at <= end + slack
    )


def _has_unnamed_event(events: cabc.Sequence[KacheEvent]) -> bool:
    """Say whether any candidate event lacks a crate identity.

    Returns
    -------
    bool
        Whether a candidate event could belong to any overlapping request.
    """
    return any(not event.crate_name for event in events)


def _verdict_of(event: KacheEvent, *, is_directory_match: bool) -> Verdict:
    """Map the one event a request owns to a label or a closed reason.

    A miss counts only when its own paths name the request's directory: a miss
    without them, or with other ones, proves nothing about this request.

    Returns
    -------
    Verdict
        A label, or ``kache_unmapped`` for a result that is not one.
    """
    if event.result == "hit":
        return "hit"
    if event.result == "miss" and is_directory_match:
        return "miss"
    return "kache_unmapped"


def _assignable_rivals(
    request: AdmittedRequest,
    peers: cabc.Sequence[AdmittedRequest],
    window: cabc.Sequence[KacheEvent],
    slack: float,
) -> tuple[AdmittedRequest, ...] | None:
    """Find peers after proving a distinct owner for every candidate event.

    Returns
    -------
    tuple[AdmittedRequest, ...] | None
        Every peer that could own any candidate event, or ``None`` when no
        complete assignment exists within the work budget.
    """
    if not window:
        return ()
    candidate_graph = _candidate_owners(request, peers, window, slack)
    if candidate_graph is None:
        return None
    candidate_owners, relevant_peer_indices, work = candidate_graph
    if not has_one_to_one_assignment(candidate_owners, MAX_ASSIGNMENT_WORK - work):
        return None
    return tuple(peers[index - 1] for index in sorted(relevant_peer_indices))


def _window_requires_ambiguity(
    window: cabc.Sequence[KacheEvent], rivals: cabc.Sequence[AdmittedRequest]
) -> bool:
    """Say whether the window has too many events or contested unnamed evidence.

    Returns
    -------
    bool
        Whether the current request cannot safely own an event in the window.
    """
    return len(window) > 1 + len(rivals) or (
        bool(rivals) and _has_unnamed_event(window)
    )


def resolve(
    request: AdmittedRequest,
    peers: cabc.Sequence[AdmittedRequest],
    events: cabc.Sequence[KacheEvent],
    slack: float,
) -> Resolution:
    """Decide one request's verdict from the events and the other requests.

    Overlapping requests of the same crate are peers for named events. An
    unnamed event can belong to any overlapping request, regardless of crate.
    The peers and request are the writers the supervisor admitted. Under the
    assumption that every kache writer was admitted, events in the window may
    number at most one per request; more makes attribution ambiguous. If an
    unadmitted writer exists, event counts alone cannot establish ownership of
    an unnamed hit. A miss is matched by the directory it rebuilt into. A hit
    has no such identity, so it is accepted only when this request has no peer
    and exactly one event.

    Parameters
    ----------
    request : AdmittedRequest
        The request being resolved.
    peers : Sequence[AdmittedRequest]
        Every other admitted request the caller still remembers.
    events : Sequence[KacheEvent]
        The events nobody has claimed yet.
    slack : float
        Seconds either side of a request's life in which its event may fall.

    Returns
    -------
    Resolution
        The verdict, consumed events and late-event state.

    Examples
    --------
    >>> from buildlimits.kache_values import OutputDirectory
    >>> request = AdmittedRequest("g", "c", OutputDirectory("/o"), 10.0, 12.0)
    >>> hit = KacheEvent("c", "hit", 11.0)
    >>> resolve(request, (), (hit,), 1.0).verdict
    'hit'
    >>> resolve(request, (), (), 1.0).verdict
    'kache_evidence_missing'
    """
    window = tuple(event for event in events if _in_window(request, event, slack))
    rivals = _assignable_rivals(request, peers, window, slack)
    if rivals is None:
        return Resolution("kache_ambiguous", (), is_awaiting=True)
    return _resolve_window(request, window, rivals)


def _resolve_window(
    request: AdmittedRequest,
    window: tuple[KacheEvent, ...],
    rivals: tuple[AdmittedRequest, ...],
) -> Resolution:
    """Resolve an event window after all possible owners are assigned.

    Returns
    -------
    Resolution
        The label or closed reason and any event safely consumed.
    """
    if _window_requires_ambiguity(window, rivals):
        return Resolution("kache_ambiguous", (), is_awaiting=True)
    ours = tuple(event for event in window if is_ours(request, event))
    if len(ours) > 1:
        return Resolution("kache_ambiguous", (), is_awaiting=True)
    if ours:
        if any(is_ours(peer, ours[0]) for peer in rivals):
            return Resolution("kache_ambiguous", (), is_awaiting=True)
        return Resolution(_verdict_of(ours[0], is_directory_match=True), ours)
    return _anonymous(window, has_rivals=bool(rivals))


def unavailable_evidence() -> Resolution:
    """Return the domain result when the adapter has no complete log window.

    Returns
    -------
    Resolution
        Missing evidence with no claimed event and the request left awaiting.
    """
    return Resolution("kache_evidence_missing", (), is_awaiting=True)


def _anonymous(window: tuple[KacheEvent, ...], *, has_rivals: bool) -> Resolution:
    """Resolve a request none of whose events names its output directory.

    Such an event is a hit, or a miss kache reported without paths. Neither
    carries an identity, so it is accepted only for a request with no peer.

    Returns
    -------
    Resolution
        The sole event's verdict, or the reason none can be given.
    """
    if not window:
        return Resolution("kache_evidence_missing", (), is_awaiting=True)
    if has_rivals:
        return Resolution("kache_ambiguous", (), is_awaiting=True)
    (only,) = window
    if only.out_directories:
        return Resolution("kache_ambiguous", (), is_awaiting=True)
    return Resolution(_verdict_of(only, is_directory_match=False), window)
