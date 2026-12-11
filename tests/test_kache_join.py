"""The pure join between admitted kache requests and kache's event log (ADR 014)."""

import typing as typ

import pytest
from hypothesis import given
from hypothesis import strategies as st

from buildlimits.kache_join import (
    AdmittedRequest,
    KacheEvent,
    resolve,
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


def test_an_extra_event_in_the_window_is_a_foreign_writer() -> None:
    """More events than admitted requests means someone else wrote one."""
    events = [_event("local_hit"), _event("local_hit", at=106.0)]
    assert _verdict(_request(), events) == "kache_ambiguous", "never a guessed hit"


def test_a_foreign_miss_in_another_directory_is_not_this_requests_hit() -> None:
    """A miss that built somewhere else is not evidence about this request."""
    assert _verdict(_request(), [_event("miss", out="/elsewhere")]) == (
        "kache_ambiguous"
    ), "the paths contradict the request's output directory"


def test_concurrent_requests_of_one_name_are_told_apart_only_by_a_miss() -> None:
    """Only a miss names its output directory, so a hit with a peer is ambiguous."""
    first = _request("g1", out="/o1")
    second = _request("g2", start=102.0, end=109.0, out="/o2")
    events = [_event("miss", out="/o1"), _event("local_hit", at=106.0)]
    assert _verdict(first, events, (second,)) == "miss", "matched by its directory"
    assert _verdict(second, events, (first,)) == "kache_ambiguous", "no identity"


def test_a_request_with_a_peer_and_no_directory_match_is_ambiguous() -> None:
    """Two admitted requests and one anonymous event cannot be assigned."""
    first = _request("g1", out="/o1")
    second = _request("g2", start=102.0, end=109.0, out="/o2")
    assert _verdict(first, [_event("local_hit")], (second,)) == "kache_ambiguous", (
        "Two admitted requests and one anonymous event cannot be assigned"
    )


def test_two_events_for_one_directory_are_ambiguous() -> None:
    """Two misses that both name this directory cannot both be its request."""
    events = [_event("miss", out="/o1"), _event("miss", out="/o1", at=106.0)]
    assert _verdict(_request(), events) == "kache_ambiguous", "a duplicate writer"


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
    assert _verdict(started_next, [_event()], (owed,)) == "kache_ambiguous", (
        "an owed event keeps its request a peer"
    )
    assert _verdict(started_next, [_event()], (settled,)) == "hit", (
        "a settled request is not a peer"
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
