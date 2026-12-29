"""Keep the kache coordinator under load across multiple group completions."""

from pathlib import Path

import pytest
from kache_label_fixtures import KacheLabelWorld

ACTIVE_FLOOR = 4
"""Minimum simultaneously active groups in the controlled drive."""


def _active_groups(world: KacheLabelWorld) -> tuple[str, ...]:
    """Return groups whose admitted requests have not ended."""
    return tuple(
        group_id
        for group_id, item in world.labels._requests.items()
        if item.request.ended is None
    )


def _assert_active_floor(world: KacheLabelWorld) -> tuple[str, ...]:
    """Require the coordinator to retain at least four live requests."""
    active = _active_groups(world)
    assert len(active) >= ACTIVE_FLOOR, (
        f"only {len(active)} active groups remain; expected at least {ACTIVE_FLOOR}",
        active,
    )
    return active


def _admit(world: KacheLabelWorld, group_id: str, crate_name: str) -> None:
    """Add a distinct live group to the actual kache label coordinator."""
    world.admit(group_id, f"/out/{group_id}", name=crate_name)


def _replace_before_completion(
    world: KacheLabelWorld, finished_group: str, replacement_group: str
) -> str | None:
    """Keep the active floor while one group completes and another joins."""
    _admit(world, replacement_group, f"replacement-{replacement_group}")
    active_before = _assert_active_floor(world)
    assert len(active_before) == ACTIVE_FLOOR + 1, (
        "one replacement joins before the completion",
        active_before,
    )
    verdict = world.end(finished_group)
    active_after = _assert_active_floor(world)
    assert len(active_after) == ACTIVE_FLOOR, (
        "one completion leaves the active floor continuously occupied",
        active_after,
    )
    return verdict


def test_known_and_ambiguous_results_stay_associated_under_sustained_load(
    tmp_path: Path,
) -> None:
    """Keep four groups active while known and contested outcomes complete."""
    world = KacheLabelWorld(tmp_path)
    initial = (
        ("hit", "known-hit"),
        ("miss", "known-miss"),
        ("ambiguous-a", "shared"),
        ("ambiguous-b", "shared"),
    )
    for group_id, crate_name in initial:
        _admit(world, group_id, crate_name)
    assert len(_assert_active_floor(world)) == ACTIVE_FLOOR, (
        "the drive begins with four admitted live groups"
    )

    world.write("local_hit", name="known-hit")
    hit = _replace_before_completion(world, "hit", "replacement-hit")
    assert hit == "hit", "the known hit stays with its crate"

    world.write("miss", name="known-miss", out="/out/miss")
    miss = _replace_before_completion(world, "miss", "replacement-miss")
    assert miss == "miss", "the rebuilt path identifies its miss"

    world.write("local_hit", name="shared")
    world.write("local_hit", name="shared")
    for group in ("ambiguous-a", "ambiguous-b"):
        verdict = _replace_before_completion(world, group, f"replacement-{group}")
        assert verdict == "kache_ambiguous", f"{group} has no unique event owner"
    assert len(_assert_active_floor(world)) == ACTIVE_FLOOR, (
        "the load continues after the final measured completion"
    )


def test_the_active_floor_control_rejects_a_quiet_point(tmp_path: Path) -> None:
    """The rendezvous guard fails if a completion is not replenished first."""
    world = KacheLabelWorld(tmp_path)
    for group_id in ("one", "two", "three", "four"):
        _admit(world, group_id, f"crate-{group_id}")
    world.end("one")

    with pytest.raises(AssertionError, match="only 3 active groups"):
        _assert_active_floor(world)


def test_a_misassociated_crate_event_is_a_negative_control(tmp_path: Path) -> None:
    """A different crate's event cannot satisfy a known request's hit."""
    world = KacheLabelWorld(tmp_path)
    world.admit("target", "/out/target", name="target-crate")
    world.write("local_hit", name="foreign-crate")

    assert world.end("target") == "kache_evidence_missing", (
        "the event is not attributed to the wrong admitted group"
    )
