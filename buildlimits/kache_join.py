"""Join admitted kache requests to kache's own event log (ADR 014 D9).

kache publishes one event per request in ``events.jsonl`` but gives a hit no
identity of its own: the event names a crate and a time, nothing that ties it
to the client that made it. The supervisor therefore never *finds* a request's
event; it only accepts one when the log and the requests it admitted agree
one to one. Anything else is withheld under a closed reason, because a label
that could belong to another writer is worse than none.

The module is pure. The caller supplies the requests, the unclaimed events and
the slack, and receives a verdict and the events it consumed.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.outcome_request_label import KacheVerdict as Verdict

_HIT_RESULTS = frozenset({"local_hit", "remote_hit"})
_MISS_RESULT = "miss"


@dc.dataclass(frozen=True, slots=True)
class KacheEvent:
    """The three fields of one kache event the join needs.

    Attributes
    ----------
    crate_name : str
        The reported crate name, or empty when the event did not name one.
    result : str
        kache's own result word, for example ``miss`` or ``local_hit``.
    at : float
        When kache wrote the event, in seconds since the epoch.
    out_paths : tuple[str, ...]
        The files a miss rebuilt. A hit carries none.
    cache_key : str | None
        kache's key, kept as a diagnostic and never as an identity.
    """

    crate_name: str
    result: str
    at: float
    out_paths: tuple[str, ...]
    cache_key: str | None


@dc.dataclass(frozen=True, slots=True)
class AdmittedRequest:
    """One kache request the supervisor admitted, with its lifetime.

    Attributes
    ----------
    group_id : str
        The admission group, which is the request's identity here.
    crate_name : str
        The ``--crate-name`` of the request, or empty for an unknown rival.
    out_dir : str
        The absolute ``--out-dir`` of the request, or empty if unknown.
    started : float
        When the supervisor composed the request, in seconds since the epoch.
    ended : float | None
        When the group's scope emptied, or ``None`` while it is live.
    is_awaiting : bool
        Whether the request ended without an event of its own. A late event may
        still be its, so it stays a peer of any request that starts within the
        slack of its end.
    """

    group_id: str
    crate_name: str
    out_dir: str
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


def _overlaps(first: AdmittedRequest, second: AdmittedRequest, slack: float) -> bool:
    """Say whether ``second`` could have written an event ``first`` might claim.

    Two requests that were running together could each own either event. A
    request that ended before ``first`` began is no rival unless it is still
    awaiting its own event and ended within the slack, because a late event of
    its could then fall in ``first``'s window.

    Returns
    -------
    bool
        ``True`` when ``second`` is a rival of ``first``.
    """
    first_end = float("inf") if first.ended is None else first.ended
    second_end = float("inf") if second.ended is None else second.ended
    is_concurrent = first.started <= second_end and second.started <= first_end
    is_late = (
        second.is_awaiting and second.started <= first.started <= second_end + slack
    )
    is_early = (
        second.is_awaiting and first.started <= second.started <= first_end + slack
    )
    return is_concurrent or is_late or is_early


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


def _event_identity_matches(peer: AdmittedRequest, event: KacheEvent) -> bool:
    """Say whether the event's identity fields fit the peer's request.

    Returns
    -------
    bool
        ``True`` when the crate name and any miss paths are compatible.
    """
    name_matches = (
        not event.crate_name
        or not peer.crate_name
        or event.crate_name == peer.crate_name
    )
    directory_matches = (
        event.result != _MISS_RESULT or not event.out_paths or _is_ours(peer, event)
    )
    return name_matches and directory_matches


def _could_own_peer_event(
    peer: AdmittedRequest, event: KacheEvent, slack: float
) -> bool:
    """Say whether an unresolved peer could still own this unclaimed event.

    Returns
    -------
    bool
        ``True`` when the peer has not settled its evidence and the event's
        name, time and (for a miss with paths) output directory fit the peer.
    """
    if peer.ended is not None and not peer.is_awaiting:
        return False
    end = float("inf") if peer.ended is None else peer.ended
    time_matches = peer.started - slack <= event.at <= end + slack
    return time_matches and _event_identity_matches(peer, event)


def _has_unnamed_event(events: cabc.Sequence[KacheEvent]) -> bool:
    """Say whether any candidate event lacks a crate identity.

    Returns
    -------
    bool
        Whether a candidate event could belong to any overlapping request.
    """
    return any(not event.crate_name for event in events)


def _directory_of(path: str) -> str:
    """Return the directory part of a rebuilt output path.

    Returns
    -------
    str
        Everything before the last slash.
    """
    return path.rpartition("/")[0]


def _is_ours(request: AdmittedRequest, event: KacheEvent) -> bool:
    """Say whether a miss event rebuilt files in this request's output directory.

    Returns
    -------
    bool
        ``True`` for a matching path or a rival with an unknown directory.
    """
    return not request.out_dir or any(
        _directory_of(path) == request.out_dir for path in event.out_paths
    )


def _verdict_of(event: KacheEvent, *, is_directory_match: bool) -> Verdict:
    """Map the one event a request owns to a label or a closed reason.

    A miss counts only when its own paths name the request's directory: a miss
    without them, or with other ones, proves nothing about this request.

    Returns
    -------
    Verdict
        A label, or ``kache_unmapped`` for a result that is not one.
    """
    if event.result in _HIT_RESULTS:
        return "hit"
    if event.result == _MISS_RESULT and is_directory_match:
        return "miss"
    return "kache_unmapped"


def _rivals(
    request: AdmittedRequest,
    peers: cabc.Sequence[AdmittedRequest],
    window: cabc.Sequence[KacheEvent],
    slack: float,
) -> tuple[AdmittedRequest, ...]:
    """Find other admitted writers that could own the same evidence.

    Returns
    -------
    tuple[AdmittedRequest, ...]
        Overlapping requests that have not settled their evidence and whose
        widened window can contain at least one candidate event.
    """
    return tuple(
        peer
        for peer in peers
        if any(_could_own_peer_event(peer, event, slack) for event in window)
        and _overlaps(request, peer, slack)
    )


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
    Together the peers are the only writers the supervisor admitted, so the
    events in the window may number at most one per request; more means a
    writer the supervisor did not admit, and every such request is withheld. A
    miss is matched by the directory it rebuilt into. A hit has no such
    identity, so it is accepted only when this request has no peer and exactly
    one event.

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
    >>> request = AdmittedRequest("g", "c", "/o", 10.0, 12.0)
    >>> hit = KacheEvent("c", "local_hit", 11.0, (), None)
    >>> resolve(request, (), (hit,), 1.0).verdict
    'hit'
    >>> resolve(request, (), (), 1.0).verdict
    'kache_evidence_missing'
    """
    window = tuple(event for event in events if _in_window(request, event, slack))
    rivals = _rivals(request, peers, window, slack)
    if _window_requires_ambiguity(window, rivals):
        return Resolution("kache_ambiguous", (), is_awaiting=True)
    ours = tuple(event for event in window if _is_ours(request, event))
    if len(ours) > 1:
        return Resolution("kache_ambiguous", (), is_awaiting=True)
    if ours:
        if any(_is_ours(peer, ours[0]) for peer in rivals):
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
    if only.out_paths:
        return Resolution("kache_ambiguous", (), is_awaiting=True)
    return Resolution(_verdict_of(only, is_directory_match=False), window)
