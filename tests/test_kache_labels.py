"""Labelling kache requests from the event log, as the supervisor drives it."""

import collections.abc as cabc
import json
import os
import typing as typ
from pathlib import Path

import pytest
from kache_label_fixtures import (
    KacheLabelWorld,
    admit_pair,
    format_event_time,
    make_entry,
)
from request_helpers import launch_pending

from buildlimits.kache_file import OSFileReader
from buildlimits.kache_request_ledger import HORIZON_SECONDS

if typ.TYPE_CHECKING:
    from buildlimits.request_composer import ComposedLaunch


def test_a_kache_request_is_composed_unchanged_and_marked_labelled(
    tmp_path: Path,
) -> None:
    """No shim: kache's compiler key and argv are the operator's own."""
    world = KacheLabelWorld(tmp_path)
    entry = make_entry("g1", "/out/1", "fixture", "/work")
    plan: ComposedLaunch = world.labels.compose_and_reserve(
        entry.request.argv, entry.request.env, entry.group_id, entry.request.cwd
    )
    assert plan.argv == tuple(entry.request.argv), "the argv is not rewritten"
    assert plan.env == dict(entry.request.env), "the environment is not rewritten"
    assert plan.is_labelled, "the plan is labelled"
    assert not entry.is_request_labelled, "only the caller updates the entry"


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ("local_hit", "hit"),
        ("miss", "miss"),
        (None, "kache_evidence_missing"),
        ("error", "kache_unmapped"),
    ],
)
def test_a_lone_request_takes_its_one_event(
    tmp_path: Path, result: str | None, expected: str
) -> None:
    """One request and the event in its window map one to one, or are withheld."""
    assert KacheLabelWorld(tmp_path).run_alone("g1", "/out/1", result) == expected, (
        "the join decides the verdict"
    )


def test_an_event_without_a_crate_name_is_unmapped_for_one_request(
    tmp_path: Path,
) -> None:
    """One candidate can report an unmapped event without a cache label."""
    world = KacheLabelWorld(tmp_path)
    world.admit("g1", "/out/1")
    world.log.write_text(
        json.dumps({"ts": format_event_time(world.now), "result": "local_hit"}) + "\n",
        encoding="utf-8",
    )

    assert world.end("g1") == "kache_unmapped", (
        "the event exists but cannot establish a cache result for its request"
    )


def test_an_unnamed_event_and_a_valid_competitor_are_ambiguous(
    tmp_path: Path,
) -> None:
    """An unknown event cannot be assigned beside another possible writer."""
    world = KacheLabelWorld(tmp_path)
    admit_pair(world)
    world.write("local_hit", name="")
    world.write("local_hit")

    assert [world.end(group) for group in ("a", "b")] == [
        "kache_ambiguous",
        "kache_ambiguous",
    ], "neither event can be safely assigned across the overlapping requests"


def test_a_partial_append_after_the_size_snapshot_withholds_the_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An incomplete competing line read after stat prevents a buffered hit."""
    world = KacheLabelWorld(tmp_path)
    world.admit("g1", "/out/1")
    world.log.touch()
    stamp = format_event_time(world.now)
    event = json.dumps({"ts": stamp, "crate_name": "fixture", "result": "local_hit"})
    original_open = Path.open
    original_fstat = OSFileReader.fstat
    appended = False

    def append_after_snapshot(descriptor: int) -> os.stat_result:
        """Append incomplete evidence after sizing the file but before reading it."""
        nonlocal appended
        status = original_fstat(descriptor)
        if not appended:
            appended = True
            with original_open(world.log, "ab") as handle:
                handle.write(f'{event}\n{{"ts":'.encode())
        return status

    monkeypatch.setattr(OSFileReader, "fstat", staticmethod(append_after_snapshot))

    assert world.end("g1") == "kache_evidence_missing", (
        "the read found an unfinished competing line"
    )
    assert appended, "the partial record was appended between stat and read"


def test_an_unread_backlog_withholds_a_hit_until_a_later_request(
    tmp_path: Path,
) -> None:
    """A buffered hit is withheld while another part of the log is unread."""
    world = KacheLabelWorld(tmp_path)
    world.admit("g1", "/out/1")
    world.log.touch()
    filler = (
        json.dumps({
            "ts": format_event_time(world.now),
            "crate_name": "other",
            "result": "local_hit",
            "padding": "x" * 280,
        })
        + "\n"
    )
    target = (
        json.dumps({
            "ts": format_event_time(world.now),
            "crate_name": "fixture",
            "result": "local_hit",
        })
        + "\n"
    )
    with world.log.open("w", encoding="utf-8") as handle:
        handle.write(target)
        handle.write(filler * 3500)

    assert world.end("g1") == "kache_evidence_missing", (
        "the tail cannot label from a partial read"
    )
    assert not world.labels._tail.is_caught_up, "the first read leaves a backlog"
    assert any(event.crate_name == "fixture" for event in world.labels._tail.events), (
        "the matching hit is buffered while filler remains unread"
    )

    for _ in range(10):
        world.labels._tail.refresh_events(seen_at=world.now)
        if world.labels._tail.is_caught_up:
            break
    assert world.labels._tail.is_caught_up, "the remaining log was read"

    world.now += 2.0
    world.admit("g2", "/out/2")
    world.write("local_hit")
    assert world.end("g2") == "hit", "a later complete window is labelable"


def test_evicted_awaiting_request_withholds_an_overlapping_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request bound cannot turn an evicted peer's late event into a hit."""
    monkeypatch.setattr("buildlimits.kache_request_ledger.MAX_REMEMBERED", 1)
    world = KacheLabelWorld(tmp_path)
    world.admit("old", "/out/old")
    world.now += 0.5

    assert world.end("old") == "kache_evidence_missing", (
        "the first request has no event yet"
    )

    world.now += 0.5
    world.admit("new", "/out/new")
    world.now += 0.5
    world.write("local_hit")

    assert world.end("new") == "kache_evidence_missing", (
        "evicting an awaiting peer keeps its possible event out of later labels"
    )
    assert [event.result for event in world.labels._tail.events] == ["local_hit"], (
        "the withheld event remains unclaimed"
    )


def test_label_source_counts_are_read_only_and_kache_is_not_windowed(
    tmp_path: Path,
) -> None:
    """The recorder sees stable source capabilities and read-only counters."""
    world = KacheLabelWorld(tmp_path)
    assert not world.labels.is_windowed, "kache supplies per-request evidence"
    with pytest.raises(TypeError):
        typ.cast("cabc.MutableMapping[str, int]", world.labels.fallbacks)["manual"] = 1
    with pytest.raises(TypeError):
        typ.cast("cabc.MutableMapping[str, int]", world.labels.evidence)["manual"] = 1


def test_overlapping_requests_without_events_remain_possible_rivals(
    tmp_path: Path,
) -> None:
    """Missing evidence is reported first, while both requests remain owed."""
    world = KacheLabelWorld(tmp_path)
    world.admit("a", "/out/a")
    world.admit("b", "/out/b")
    world.log.touch()

    assert world.end("a") == "kache_evidence_missing", "the empty window has no event"
    assert world.end("b") == "kache_evidence_missing", "the peer also has no event"

    world.admit("later", "/out/later")
    world.write("local_hit")
    assert world.end("later") == "kache_ambiguous", (
        "both missing requests remain eligible for a later event"
    )


def test_a_sequential_missing_request_stays_a_peer_without_eviction(
    tmp_path: Path,
) -> None:
    """An owed event blocks a later hit while the peer remains remembered."""
    world = KacheLabelWorld(tmp_path)
    world.admit("missing", "/out/missing")
    world.log.touch()

    assert world.end("missing") == "kache_evidence_missing", "no event has arrived"
    world.now += 0.5
    world.admit("later", "/out/later")
    world.write("local_hit")

    assert len(world.labels._requests) == 2, (
        "the request-count cap did not evict a peer"
    )
    assert world.end("later") == "kache_ambiguous", (
        "the hit could still be the missing request's late event"
    )


def test_an_ended_peer_expires_after_its_window_and_horizon(
    tmp_path: Path,
) -> None:
    """An old awaiting peer expires when no live request can use its event."""
    world = KacheLabelWorld(tmp_path)
    world.admit("old", "/out/old")
    assert world.end("old") == "kache_evidence_missing", "the old event is absent"

    world.now += HORIZON_SECONDS + 2.0
    world.admit("unrelated", "/out/unrelated", name="other")
    world.write("local_hit", name="other")

    assert world.end("unrelated") == "hit", "the unrelated window is complete"
    assert "old" not in world.labels._requests, (
        "no live request retained the expired peer"
    )


def test_a_relative_output_directory_is_resolved_against_the_request(
    tmp_path: Path,
) -> None:
    """Kache reports absolute paths, so the request's own must be too."""
    world = KacheLabelWorld(tmp_path)
    world.admit("g1", "target/debug/deps", cwd="/work")
    world.now += 0.5
    world.write("miss", out="/work/target/debug/deps")
    assert world.end("g1") == "miss", "the relative directory matched the miss paths"


def test_a_foreign_writer_withholds_the_label(tmp_path: Path) -> None:
    """Two events for one admitted request: one is not ours."""
    world = KacheLabelWorld(tmp_path)
    world.admit("g1", "/out/1")
    world.now += 0.5
    world.write("local_hit")
    world.write("local_hit")
    assert world.end("g1") == "kache_ambiguous", "a second writer withholds both"


def test_concurrent_same_name_requests_are_told_apart_only_by_a_miss(
    tmp_path: Path,
) -> None:
    """Two peers: a miss names its directory, an anonymous hit cannot be assigned."""
    world = KacheLabelWorld(tmp_path)
    world.admit("g1", "/out/1")
    world.admit("g2", "/out/2")
    world.now += 0.5
    world.write("miss", out="/out/1")
    world.write("local_hit")
    assert [world.end("g1"), world.end("g2")] == ["miss", "hit"], (
        "the miss names the first request and the claimed event leaves one hit"
    )


def test_an_event_is_claimed_once(tmp_path: Path) -> None:
    """Sequential requests of one name each need their own event."""
    world = KacheLabelWorld(tmp_path)
    assert world.run_alone("g1", "/out/1", "local_hit") == "hit", "the first claims it"
    world.now += 5.0
    assert world.run_alone("g2", "/out/2", None) == "kache_evidence_missing", (
        "the second has none left"
    )


def test_a_group_that_never_ran_leaves_no_state(tmp_path: Path) -> None:
    """A discarded group is forgotten and cannot be a peer."""
    world = KacheLabelWorld(tmp_path)
    world.admit("g1", "/out/1")
    world.admit("g2", "/out/2")
    world.labels.discard("g2")
    world.now += 0.5
    world.write("local_hit")
    assert [world.end("g1"), world.end("g2")] == ["hit", None], (
        "g1 has no peer and g2 has no evidence"
    )


def test_a_group_is_collected_once_and_an_unplanned_one_never(tmp_path: Path) -> None:
    """Only planned groups are collected, and only once."""
    world = KacheLabelWorld(tmp_path)
    assert world.end("g9") is None, "g9 was never planned"
    assert world.run_alone("g1", "/out/1", "local_hit") == "hit", "g1 is collected"
    assert world.end("g1") is None, "and only once"


@pytest.mark.parametrize(
    ("argv", "env", "reason"),
    [
        (("rustc", "-vV"), {}, "request_unparsed"),
        (("rustc", "--crate-name", "x"), {}, "request_unparsed"),
        (
            ("rustc", "--crate-name", "x", "--out-dir", "/o", "l.rs"),
            {"KACHE_RUNTIME_DIR": "/elsewhere"},
            "events_unavailable",
        ),
    ],
)
def test_a_request_that_cannot_be_joined_closes_immediately(
    tmp_path: Path, argv: tuple[str, ...], env: dict[str, str], reason: str
) -> None:
    """Unparsable argv or a relocated log falls back, with a closed reason."""
    world = KacheLabelWorld(tmp_path)
    entry = launch_pending(argv, env=env)
    entry.group_id = "g1"
    plan = world.labels.compose_and_reserve(
        argv, entry.request.env, entry.group_id, entry.request.cwd
    )
    assert (plan.is_labelled, entry.is_request_labelled) == (True, False), (
        "the request bypasses the counter window"
    )
    assert world.labels.fallbacks == {reason: 1}, "the closed reason is counted"
    assert world.end("g1") == "kache_evidence_missing", "closed immediately"


def test_the_evidence_counters_surface_what_the_tail_saw(tmp_path: Path) -> None:
    """Unclaimed events and malformed lines are visible, not silent."""
    world = KacheLabelWorld(tmp_path)
    world.admit("g1", "/out/1")
    world.now += 0.5
    world.write("local_hit", name="unrelated")
    with world.log.open("a", encoding="utf-8") as handle:
        handle.write("garbage\n")
    world.end("g1")
    assert world.labels.evidence["malformed"] == 1, "the garbage line was counted"
    world.now += 600.0
    world.run_alone("g2", "/out/2", None)
    assert world.labels.evidence["unclaimed"] == 1, "the stranger's event expired"
