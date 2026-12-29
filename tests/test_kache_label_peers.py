"""Kache label tests for competing and retained peer requests."""

import tempfile
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from kache_label_fixtures import KacheLabelWorld, admit_pair, make_entry

from buildlimits.kache_directory import output_directory
from buildlimits.kache_join import AdmittedRequest, KacheEvent, resolve


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_shared_directory_cannot_identify_a_miss(
    tmp_path: Path, order: tuple[str, str]
) -> None:
    """Neither completion order identifies the writer of shared outputs."""
    world = KacheLabelWorld(tmp_path)
    for group in ("a", "b"):
        world.admit(group, "/shared")
    world.write("miss", out="/shared")
    world.write("local_hit")
    assert [world.end(group) for group in order] == ["kache_ambiguous"] * 2, (
        "the shared directory proves neither identity"
    )


def test_settled_peer_cannot_account_for_an_extra_event(tmp_path: Path) -> None:
    """A peer that claimed its event cannot excuse a later foreign event."""
    world = KacheLabelWorld(tmp_path)
    admit_pair(world, write_misses=True)

    assert world.end("a") == "miss", "a owns the miss in its directory"
    world.now += 0.25
    world.write("local_hit")

    assert world.end("b") == "kache_ambiguous", (
        "the settled peer cannot account for the foreign hit"
    )


def test_awaiting_peer_outside_the_event_window_is_not_an_allowance() -> None:
    """An awaiting peer cannot account for an event beyond its widened life."""
    current = AdmittedRequest(
        "current", "fixture", output_directory("/current"), 100.0, 110.0
    )
    awaiting = AdmittedRequest(
        "awaiting",
        "fixture",
        output_directory("/awaiting"),
        90.0,
        99.8,
        is_awaiting=True,
    )
    events = (
        KacheEvent(
            "fixture",
            "miss",
            101.5,
            ("/current/lib.rlib",),
            None,
            (output_directory("/current/lib.rlib", is_file=True),),
        ),
        KacheEvent("fixture", "hit", 102.0, (), None),
    )

    resolution = resolve(current, (awaiting,), events, 1.0)

    assert resolution.verdict == "kache_ambiguous", (
        "neither observed event falls in the awaiting peer's event window"
    )
    assert not resolution.claimed, "ambiguous evidence remains available"


def test_two_awaiting_peers_cannot_allow_the_same_early_event(tmp_path: Path) -> None:
    """Two peers cannot account for one early hit and two later events."""
    world = KacheLabelWorld(tmp_path)
    world.now -= 1.0
    world.admit("b", "/out/b")
    world.admit("c", "/out/c")
    world.now += 1.0
    world.admit("a", "/out/a")
    world.now += 1.0
    world.write("local_hit")

    assert world.end("b") == "kache_ambiguous", "b shares the early hit"
    assert world.end("c") == "kache_ambiguous", "c shares the early hit"
    world.now += 4.0
    world.write("local_hit")
    world.now += 1.0
    world.write("miss", out="/out/a")
    world.now += 4.0

    assert world.end("a") == "kache_ambiguous", (
        "b and c cannot each count the same early hit against A's surplus events"
    )


@given(st.lists(st.integers(min_value=0, max_value=4), min_size=2, max_size=5))
def test_generated_peer_windows_cannot_reuse_one_early_hit(
    end_offsets: list[int],
) -> None:
    """Different peer windows and directories still need distinct events."""
    current = AdmittedRequest(
        "current", "fixture", output_directory("/out/current"), 100.0, 110.0
    )
    peers = tuple(
        AdmittedRequest(
            f"peer-{index}",
            "fixture",
            output_directory(f"/out/peer-{index}"),
            98.0 + offset / 10,
            99.5 + offset / 10,
            is_awaiting=True,
        )
        for index, offset in enumerate(end_offsets)
    )
    events = (
        KacheEvent("fixture", "hit", 100.5, (), "early"),
        KacheEvent("fixture", "hit", 105.0, (), "current-hit"),
        KacheEvent(
            "fixture",
            "miss",
            106.0,
            ("/out/current/lib.rlib",),
            "miss",
            (output_directory("/out/current/lib.rlib", is_file=True),),
        ),
    )

    resolution = resolve(current, peers, events, 1.0)

    assert resolution.verdict == "kache_ambiguous", (
        "the shared early hit cannot give every awaiting peer a separate allowance"
    )
    assert not resolution.claimed, "an infeasible assignment consumes no event"


@pytest.mark.parametrize("gap", [1.5, 2.0])
def test_late_event_is_retained_across_two_slack_intervals(
    tmp_path: Path, gap: float
) -> None:
    """An event shared across widened windows stays available to later joins."""
    world = KacheLabelWorld(tmp_path)
    started = world.now
    world.admit("a", "/out/a")
    world.now = started + 100.0
    assert world.end("a") == "kache_evidence_missing", "A ends awaiting its event"

    world.now = started + 99.0 + gap
    world.write("local_hit")
    world.now = started + 100.0 + gap
    world.admit("b", "/out/b")

    assert world.end("b") == "kache_ambiguous", "B cannot claim A's late hit"
    world.admit("c", "/out/c")
    world.now += 0.25
    assert world.end("c") == "kache_ambiguous", (
        "B's refusal leaves the shared event available to C's join"
    )


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_distinct_directory_misses_stay_labelled_in_either_order(
    tmp_path: Path, order: tuple[str, str]
) -> None:
    """The peer-count fix keeps valid directory-based miss attribution."""
    world = KacheLabelWorld(tmp_path)
    admit_pair(world, write_misses=True)

    assert [world.end(group) for group in order] == ["miss", "miss"], (
        "each output directory still identifies its own request"
    )


@st.composite
def _settlement_orders(draw: st.DrawFn) -> list[str]:
    """Generate group counts with a complete settlement order."""
    count = draw(st.integers(min_value=2, max_value=5))
    return draw(st.permutations(tuple(f"g{index}" for index in range(count))))


@given(_settlement_orders())
def test_generated_settlement_orders_reject_a_post_claim_extra_event(
    order: list[str],
) -> None:
    """Every settlement order fails closed after one owner claims its event."""
    with tempfile.TemporaryDirectory() as directory:
        world = KacheLabelWorld(Path(directory))
        for group in order:
            world.admit(group, f"/out/{group}")
        for group in order:
            world.write("miss", out=f"/out/{group}")

        first, second = order[:2]
        assert world.end(first) == "miss", "the first owner claims its unique miss"
        world.now += 0.25
        world.write("local_hit")

        for group in (second, *order[2:]):
            assert world.end(group) == "kache_ambiguous", (
                f"settled {first} cannot account for an extra event in {group}'s window"
            )


def test_ambiguous_hit_is_not_a_later_requests_evidence(tmp_path: Path) -> None:
    """A later request inside the slack cannot inherit an unclaimed hit."""
    world = KacheLabelWorld(tmp_path)
    world.admit("a", "/a")
    world.admit("b", "/b")
    world.write("local_hit")
    for group in ("a", "b"):
        assert world.end(group) == "kache_ambiguous", "no unique writer"
    world.now += 0.25
    assert world.run_alone("c", "/c", None) == "kache_ambiguous", "still contested"


def test_damaged_log_withholds_every_overlapping_request(tmp_path: Path) -> None:
    """A valid foreign event cannot replace missing evidence for either group."""
    world = KacheLabelWorld(tmp_path)
    world.admit("a", "/a")
    world.admit("b", "/b", name="other")
    world.log.write_text("garbage\n", encoding="utf-8")
    world.write("local_hit")
    world.write("local_hit", name="other")
    for group in ("a", "b"):
        assert world.end(group) == "kache_evidence_missing", "incomplete log"
    world.now += 5.0
    assert world.run_alone("c", "/c", "local_hit") == "hit", "clean window"


@pytest.mark.parametrize("bound", ["age", "count"])
def test_a_long_request_cannot_inherit_a_short_peers_hit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bound: str
) -> None:
    """An evicted owner must not leave a usable anonymous hit behind."""
    if bound == "count":
        monkeypatch.setattr("buildlimits.kache_request_ledger.MAX_REMEMBERED", 2)
    world = KacheLabelWorld(tmp_path)
    world.admit("short", "/a")
    world.admit("long", "/b")
    world.write("local_hit")
    assert world.end("short") == "kache_ambiguous", "two possible owners"
    world.now += 40
    world.admit("unrelated", "/c", name="other")
    world.end("unrelated")
    assert world.end("long") in {"kache_ambiguous", "kache_evidence_missing"}, (
        "the short peer could have written the hit"
    )


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
@pytest.mark.parametrize("has_runtime", [True, False])
def test_an_unjoinable_peer_can_still_write_the_observed_log(
    tmp_path: Path, order: tuple[str, str], *, has_runtime: bool
) -> None:
    """An explicit runtime or unknown crate cannot rule out a rival writer."""
    world = KacheLabelWorld(tmp_path)
    request = make_entry("a", "/a", "fixture", "/work").request
    argv = request.argv if has_runtime else ("rustc", "@args")
    env = {"KACHE_RUNTIME_DIR": str(tmp_path)} if has_runtime else {}
    world.labels.compose_and_reserve(argv, env, "a", request.cwd)
    world.admit("b", "/b")
    world.write("local_hit")
    assert {group: world.end(group) for group in order} == {
        "a": "kache_evidence_missing",
        "b": "kache_ambiguous",
    }, "neither request owns the hit uniquely"
