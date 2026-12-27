"""Kache label tests for competing and retained peer requests."""

from pathlib import Path

import pytest
from kache_label_fixtures import KacheLabelWorld, make_entry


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
        monkeypatch.setattr("buildlimits.kache_labels.MAX_REMEMBERED", 2)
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
