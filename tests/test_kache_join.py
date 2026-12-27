"""The pure join between admitted kache requests and kache's event log (ADR 014)."""

import dataclasses as dc
import itertools as it
import typing as typ

import pytest
from hypothesis import given
from hypothesis import strategies as st

from buildlimits.kache_assignment import has_one_to_one_assignment
from buildlimits.kache_join import (
    AdmittedRequest,
    KacheEvent,
    resolve,
    unavailable_evidence,
)

_SLACK = 1.0
_LABELS = {"hit", "miss"}
_UNATTRIBUTED = {"kache_ambiguous", "kache_evidence_missing", "kache_unmapped"}


def _request(
    group: str = "g1", *, start: float = 100.0, end: float = 110.0, out: str = "/o1"
) -> AdmittedRequest:
    """Build one admitted request that has ended."""
    return AdmittedRequest(group, "fixture", out, start, end)


def _event(
    result: str = "local_hit",
    *,
    at: float = 105.0,
    name: str = "fixture",
    out: str | None = None,
) -> KacheEvent:
    """Build one kache event, with output paths only for a miss."""
    paths = () if out is None else (f"{out}/libfixture.rlib", f"{out}/fixture.d")
    return KacheEvent(name, result, at, paths, "k")


def _verdict(
    request: AdmittedRequest,
    events: list[KacheEvent],
    peers: tuple[AdmittedRequest, ...] = (),
) -> str:
    """Resolve one request and return its verdict."""
    return resolve(request, peers, tuple(events), _SLACK).verdict


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([_event("local_hit")], "hit"),
        ([_event("remote_hit")], "hit"),
        ([_event("miss", out="/o1")], "miss"),
        ([], "kache_evidence_missing"),
        ([_event("error")], "kache_unmapped"),
        ([_event("skip")], "kache_unmapped"),
        ([_event("miss")], "kache_unmapped"),
        ([_event("local_hit", at=50.0)], "kache_evidence_missing"),
        ([_event("local_hit", name="other")], "kache_evidence_missing"),
    ],
)
def test_a_lone_request_takes_its_one_matching_event(
    events: list[KacheEvent], expected: str
) -> None:
    """One admitted request and one event in its window map one to one."""
    assert _verdict(_request(), events) == expected, "the join table decides"


def test_missing_and_ambiguous_requests_remain_awaiting() -> None:
    """The domain result carries whether a late event can still be a peer."""
    missing = resolve(_request(), (), (), _SLACK)
    live_peer = AdmittedRequest("g2", "fixture", "/o2", 100.0, None)
    ambiguous = resolve(_request(), (live_peer,), (_event(),), _SLACK)

    assert missing.verdict == "kache_evidence_missing", "the event did not arrive"
    assert missing.is_awaiting, "a late event can still belong to the request"
    assert ambiguous.verdict == "kache_ambiguous", "the hit has a possible rival"
    assert ambiguous.is_awaiting, "the rival must remain visible to later joins"


def test_incomplete_event_history_remains_awaited() -> None:
    """The adapter's incomplete-tail fact is resolved as missing evidence."""
    resolution = unavailable_evidence()

    assert resolution.verdict == "kache_evidence_missing", "the log is incomplete"
    assert not resolution.claimed, "no event can be safely consumed"
    assert resolution.is_awaiting, "the request remains a possible late-event peer"


def test_an_extra_event_in_the_window_is_a_foreign_writer() -> None:
    """More events than admitted requests means someone else wrote one."""
    events = [_event("local_hit"), _event("local_hit", at=106.0)]
    assert _verdict(_request(), events) == "kache_ambiguous", "never a guessed hit"


def test_a_foreign_miss_in_another_directory_is_not_this_requests_hit() -> None:
    """A miss that built somewhere else is not evidence about this request."""
    assert _verdict(_request(), [_event("miss", out="/elsewhere")]) == (
        "kache_ambiguous"
    ), "the paths contradict the request's output directory"


def test_a_peer_cannot_account_for_a_miss_outside_its_directory() -> None:
    """The event budget counts only peers that could own the extra miss."""
    request = _request("g1", out="/o1")
    peer = AdmittedRequest("g2", "fixture", "/o2", 100.0, None)
    events = [_event("miss", out="/o1"), _event("miss", at=106.0, out="/other")]

    assert _verdict(request, events, (peer,)) == "kache_ambiguous", (
        "the peer cannot explain a second miss outside its output directory"
    )


def test_concurrent_requests_of_one_name_are_told_apart_only_by_a_miss() -> None:
    """Only a miss names its output directory, so a hit with a peer is ambiguous."""
    first = _request("g1", out="/o1")
    second = AdmittedRequest("g2", "fixture", "/o2", 102.0, None)
    events = [_event("miss", out="/o1"), _event("local_hit", at=106.0)]
    assert _verdict(first, events, (second,)) == "miss", "matched by its directory"
    assert _verdict(second, [_event("local_hit", at=106.0)], (first,)) == "hit", (
        "after the miss is claimed, the settled peer cannot obscure the remaining hit"
    )


def test_a_request_with_a_peer_and_no_directory_match_is_ambiguous() -> None:
    """Two admitted requests and one anonymous event cannot be assigned."""
    first = _request("g1", out="/o1")
    second = AdmittedRequest("g2", "fixture", "/o2", 102.0, None)
    assert _verdict(first, [_event("local_hit")], (second,)) == "kache_ambiguous", (
        "Two admitted requests and one anonymous event cannot be assigned"
    )


def test_two_events_for_one_directory_are_ambiguous() -> None:
    """Two misses that both name this directory cannot both be its request."""
    events = [_event("miss", out="/o1"), _event("miss", out="/o1", at=106.0)]
    assert _verdict(_request(), events) == "kache_ambiguous", "a duplicate writer"


@st.composite
def _candidate_graphs(draw: st.DrawFn) -> tuple[tuple[int, ...], ...]:
    """Generate small event-to-owner graphs for comparison with an oracle."""
    event_count = draw(st.integers(min_value=0, max_value=5))
    owner_count = draw(st.integers(min_value=1, max_value=5))
    return tuple(
        tuple(
            draw(
                st.lists(
                    st.integers(min_value=0, max_value=owner_count - 1),
                    unique=True,
                    max_size=owner_count,
                )
            )
        )
        for _ in range(event_count)
    )


def _oracle_has_one_to_one_assignment(
    candidate_owners: tuple[tuple[int, ...], ...],
) -> bool:
    """Enumerate distinct owner choices for a small candidate graph."""
    owner_count = (
        max((max(owners, default=-1) for owners in candidate_owners), default=-1) + 1
    )
    return any(
        all(owner in candidate_owners[index] for index, owner in enumerate(assignment))
        for assignment in it.permutations(range(owner_count), len(candidate_owners))
    )


@given(_candidate_graphs())
def test_assignment_matches_generated_small_graph_oracle(
    candidate_owners: tuple[tuple[int, ...], ...],
) -> None:
    """The bounded matcher agrees with exhaustive distinct-owner choices."""
    assert has_one_to_one_assignment(candidate_owners, 10_000) == (
        _oracle_has_one_to_one_assignment(candidate_owners)
    ), "each event needs a different eligible request"


def test_assignment_fails_closed_when_its_edge_budget_is_exhausted() -> None:
    """An incomplete matching search never authorizes an attribution."""
    graph = ((0, 1), (0, 1))

    assert not has_one_to_one_assignment(graph, 1), (
        "an unfinished search is treated as no proven assignment"
    )


def test_a_peer_that_does_not_overlap_is_not_a_peer() -> None:
    """Sequential requests of one name resolve on their own."""
    later = _request("g2", start=200.0, end=210.0)
    events = [_event("local_hit")]
    assert _verdict(_request(), events) == "hit", "the later request is no peer"
    assert resolve(later, (_request(),), (), _SLACK).verdict == (
        "kache_evidence_missing"
    ), "and its own window holds no event"


def test_a_request_that_is_still_owed_an_event_is_a_peer_within_the_slack() -> None:
    """A late event of the previous request could be mistaken for this one's."""
    owed = AdmittedRequest("g0", "fixture", "/o0", 90.0, 99.8, is_awaiting=True)
    settled = AdmittedRequest("g0", "fixture", "/o0", 90.0, 99.8)
    started_next = _request(start=100.0, end=110.0)
    assert _verdict(started_next, [_event(at=100.5)], (owed,)) == "kache_ambiguous", (
        "an owed event keeps its request a peer"
    )
    assert _verdict(started_next, [_event(at=100.5)], (settled,)) == "hit", (
        "a settled request is not a peer"
    )


@pytest.mark.parametrize(
    ("gap", "event_at", "expected"),
    [
        (1.0, 100.5, "kache_ambiguous"),
        (1.5, 100.75, "kache_ambiguous"),
        (2.0, 101.0, "kache_ambiguous"),
        (2.01, 101.01, "hit"),
    ],
)
def test_awaiting_peer_eligibility_follows_both_widened_windows(
    gap: float, event_at: float, expected: str
) -> None:
    """An awaiting peer owns events through the two-slack window boundary."""
    awaiting = AdmittedRequest("old", "fixture", "/old", 90.0, 100.0, is_awaiting=True)
    later = _request("new", start=100.0 + gap, end=110.0 + gap, out="/new")
    event = _event(at=event_at)

    resolution = resolve(later, (awaiting,), (event,), _SLACK)

    assert resolution.verdict == expected, (
        "both request windows govern peer eligibility"
    )
    if expected == "kache_ambiguous":
        assert not resolution.claimed, "ambiguous peer evidence stays available"
    else:
        assert resolution.claimed == (event,), (
            "an event outside the peer window is owned"
        )


def test_sequential_requests_that_each_settled_never_collide() -> None:
    """Back-to-back requests that each claimed an event are not rivals."""
    previous = AdmittedRequest("g0", "fixture", "/o0", 99.0, 99.9)
    assert _verdict(_request(start=100.0), [_event()], (previous,)) == "hit", (
        "back-to-back settled requests do not collide"
    )


def test_a_live_request_is_judged_to_the_given_clock() -> None:
    """A request that has not ended is still a peer for its overlap."""
    live = AdmittedRequest("g2", "fixture", "/o2", 104.0, None)
    assert _verdict(_request(), [_event("local_hit")], (live,)) == "kache_ambiguous", (
        "A request that has not ended is still a peer for its overlap"
    )


def test_the_events_a_request_claims_are_reported() -> None:
    """A resolved request names the event it consumed, so none is reused."""
    event = _event("local_hit")
    assert resolve(_request(), (), (event,), _SLACK).claimed == (event,), (
        "A resolved request names the event it consumed, so none is reused (check 1)"
    )
    assert not resolve(_request(), (), (), _SLACK).claimed, (
        "A resolved request names the event it consumed, so none is reused (check 2)"
    )


_names = st.sampled_from(["fixture", "other"])
_times = st.floats(min_value=90.0, max_value=125.0, allow_nan=False)
_results = st.sampled_from(["local_hit", "remote_hit", "miss", "error", "skip"])
_outs = st.sampled_from([None, "/o1", "/o2", "/elsewhere"])


@st.composite
def _events(draw: st.DrawFn) -> KacheEvent:
    """Draw one arbitrary event, foreign or not."""
    return KacheEvent(
        draw(_names),
        draw(_results),
        draw(_times),
        tuple(f"{out}/libfixture.rlib" for out in [draw(_outs)] if out is not None),
        draw(st.sampled_from(["k", "j"])),
    )


@given(st.lists(_events(), max_size=6), _events())
def test_injecting_a_foreign_event_never_turns_a_refusal_into_a_label(
    events: list[KacheEvent], foreign: KacheEvent
) -> None:
    """Adding an event can withhold a label but never conjure one."""
    request = _request()
    before = _verdict(request, events)
    after = _verdict(request, [*events, foreign])
    if before in _UNATTRIBUTED and before != "kache_evidence_missing":
        assert after in _UNATTRIBUTED, "a refusal stays a refusal"
    if before in _LABELS:
        assert after in {before, "kache_ambiguous"}, "a label is kept or withheld"


@given(st.lists(_events(), max_size=6))
def test_a_hit_always_has_a_hit_event_in_its_window(events: list[KacheEvent]) -> None:
    """No hit is ever produced without a hit event for the request's name."""
    request = _request()
    verdict = _verdict(request, events)
    in_window = [
        event
        for event in events
        if event.crate_name == request.crate_name
        and request.started - _SLACK <= event.at <= (request.ended or 0) + _SLACK
    ]
    if verdict == "hit":
        assert [event.result for event in in_window] in (
            ["local_hit"],
            ["remote_hit"],
        ), (
            "No hit is ever produced without a hit event for the request's name (check 1)"
        )
    if verdict == "miss":
        assert any(event.result == "miss" for event in in_window), (
            "No hit is ever produced without a hit event for the request's name (check 2)"
        )


@given(
    st.lists(
        st.tuples(
            _names,
            st.floats(min_value=95.0, max_value=115.0, allow_nan=False),
            st.floats(min_value=0.1, max_value=10.0, allow_nan=False),
        ),
        min_size=1,
        max_size=5,
    ),
    st.lists(_events(), max_size=8),
)
def test_sequential_claims_never_reuse_an_event(
    request_specs: list[tuple[str, float, float]], events: list[KacheEvent]
) -> None:
    """Generated overlaps and event sets preserve one-to-one claims."""
    remembered = [
        AdmittedRequest(f"g{index}", name, f"/o{index}", start, start + duration)
        for index, (name, start, duration) in enumerate(request_specs)
    ]
    remaining = tuple(
        dc.replace(event, cache_key=str(index)) for index, event in enumerate(events)
    )
    claimed_keys: list[str] = []
    settled: dict[int, AdmittedRequest] = {}

    for index, request in enumerate(remembered):
        peers = tuple(
            settled.get(peer_index, dc.replace(other, ended=None))
            for peer_index, other in enumerate(remembered)
            if peer_index != index
        )
        resolution = resolve(request, peers, remaining, _SLACK)
        if resolution.verdict in _LABELS:
            assert len(resolution.claimed) == 1, (
                "A hit or miss has exactly one owned event"
            )
        for event in resolution.claimed:
            assert event.cache_key is not None, (
                "generated events have stable identities"
            )
            assert event.cache_key not in claimed_keys, "An event is not claimed twice"
            claimed_keys.append(event.cache_key)
        settled[index] = dc.replace(request, is_awaiting=resolution.is_awaiting)
        remaining = tuple(
            event for event in remaining if event not in resolution.claimed
        )

    assert len(claimed_keys) == len(set(claimed_keys)), "No event has two owners"


def test_the_slack_is_symmetric_around_the_request() -> None:
    """An event just inside either slack bound belongs; just outside does not."""
    edge: typ.Final = _SLACK
    assert _verdict(_request(), [_event(at=100.0 - edge)]) == "hit", (
        "An event just inside either slack bound belongs; just outside does not (check 1)"
    )
    assert _verdict(_request(), [_event(at=110.0 + edge)]) == "hit", (
        "An event just inside either slack bound belongs; just outside does not (check 2)"
    )
    assert _verdict(_request(), [_event(at=100.0 - edge - 0.01)]) == (
        "kache_evidence_missing"
    ), (
        "An event just inside either slack bound belongs; just outside does not (check 3)"
    )
