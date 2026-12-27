"""Labelling kache requests from the event log, as the supervisor drives it."""

import dataclasses as dc
import datetime as dt
import json
import typing as typ
from pathlib import Path

import pytest
from request_helpers import launch_pending

from buildlimits.effects import Exit
from buildlimits.kache_labels import KacheLabels
from buildlimits.outcome_request_label import KacheEvidence

if typ.TYPE_CHECKING:
    from buildlimits.pending_request import Pending
    from buildlimits.request_composer import ComposedLaunch

_BASE = 1_800_000_000.0
_OK = Exit(code=0, signal=None)


def _stamp(moment: float) -> str:
    """Format a time as kache does."""
    return dt.datetime.fromtimestamp(moment, dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _entry(group: str, out: str, name: str, cwd: str) -> Pending:
    """Build a pending kache request for one crate and output directory."""
    entry = launch_pending((
        "rustc",
        "--crate-name",
        name,
        "--crate-type=rlib",
        "--emit=link,dep-info",
        "--out-dir",
        out,
        "lib.rs",
    ))
    entry.group_id = group
    entry.request = dc.replace(entry.request, cwd=cwd)
    return entry


class _World:
    """A labeller over a private log and a settable clock."""

    def __init__(self, tmp_path: Path) -> None:
        """Start the clock at a fixed time over an absent log."""
        self.now = _BASE
        self.log = tmp_path / "events.jsonl"
        self.labels = KacheLabels(self.log, clock=lambda: self.now, slack=1.0)
        self.labels.start()

    def admit(
        self, group: str, out: str, *, name: str = "fixture", cwd: str = "/work"
    ) -> Pending:
        """Plan one request and return its entry."""
        entry = _entry(group, out, name, cwd)
        self.labels.compose_and_reserve(
            entry.request.argv, entry.request.env, entry.group_id, entry.request.cwd
        )
        return entry

    def write(
        self, result: str, *, name: str = "fixture", out: str | None = None
    ) -> None:
        """Append one event at the current time, rebuilding into ``out`` if given."""
        event: dict[str, object] = {
            "ts": _stamp(self.now),
            "crate_name": name,
            "result": result,
        }
        if out is not None:
            event["rebuilt_paths"] = [f"{out}/lib{name}.rlib"]
        with self.log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event) + "\n")

    def end(self, group: str) -> str | None:
        """Collect one group's evidence and return its verdict, or ``None``."""
        evidence = self.labels.take(group, _OK)
        assert evidence is None or isinstance(evidence, KacheEvidence), (
            "a kache source never yields shim evidence"
        )
        return None if evidence is None else evidence.verdict

    def run_alone(self, group: str, out: str, result: str | None) -> str | None:
        """Admit, optionally write one event, and end one request."""
        self.admit(group, out)
        self.now += 0.5
        if result is not None:
            self.write(result, out=out if result == "miss" else None)
        return self.end(group)


def test_a_kache_request_is_composed_unchanged_and_marked_labelled(
    tmp_path: Path,
) -> None:
    """No shim: kache's compiler key and argv are the operator's own."""
    world = _World(tmp_path)
    entry = _entry("g1", "/out/1", "fixture", "/work")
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
    assert _World(tmp_path).run_alone("g1", "/out/1", result) == expected, (
        "the join decides the verdict"
    )


def test_a_partial_append_after_the_size_snapshot_withholds_the_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An incomplete competing line read after stat prevents a buffered hit."""
    world = _World(tmp_path)
    world.admit("g1", "/out/1")
    world.log.touch()
    stamp = _stamp(world.now)
    event = json.dumps({"ts": stamp, "crate_name": "fixture", "result": "local_hit"})
    original_open = Path.open
    appended = False

    def append_after_stat(path: Path, mode: str = "r") -> typ.IO[typ.Any]:
        """Append incomplete evidence after sizing the file but before reading it."""
        nonlocal appended
        is_reading_log = path == world.log and mode == "rb"
        if is_reading_log and not appended:
            appended = True
            with original_open(path, "ab") as handle:
                handle.write(f'{event}\n{{"ts":'.encode())
        return original_open(path, mode)

    monkeypatch.setattr(Path, "open", append_after_stat)

    assert world.end("g1") == "kache_evidence_missing", (
        "the read found an unfinished competing line"
    )
    assert appended, "the partial record was appended between stat and read"


def test_overlapping_requests_without_events_remain_possible_rivals(
    tmp_path: Path,
) -> None:
    """Missing evidence is reported first, while both requests remain owed."""
    world = _World(tmp_path)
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


def test_a_relative_output_directory_is_resolved_against_the_request(
    tmp_path: Path,
) -> None:
    """Kache reports absolute paths, so the request's own must be too."""
    world = _World(tmp_path)
    world.admit("g1", "target/debug/deps", cwd="/work")
    world.now += 0.5
    world.write("miss", out="/work/target/debug/deps")
    assert world.end("g1") == "miss", "the relative directory matched the miss paths"


def test_a_foreign_writer_withholds_the_label(tmp_path: Path) -> None:
    """Two events for one admitted request: one is not ours."""
    world = _World(tmp_path)
    world.admit("g1", "/out/1")
    world.now += 0.5
    world.write("local_hit")
    world.write("local_hit")
    assert world.end("g1") == "kache_ambiguous", "a second writer withholds both"


def test_concurrent_same_name_requests_are_told_apart_only_by_a_miss(
    tmp_path: Path,
) -> None:
    """Two peers: a miss names its directory, an anonymous hit cannot be assigned."""
    world = _World(tmp_path)
    world.admit("g1", "/out/1")
    world.admit("g2", "/out/2")
    world.now += 0.5
    world.write("miss", out="/out/1")
    world.write("local_hit")
    assert [world.end("g1"), world.end("g2")] == ["miss", "kache_ambiguous"], (
        "only the miss names its request"
    )


def test_an_event_is_claimed_once(tmp_path: Path) -> None:
    """Sequential requests of one name each need their own event."""
    world = _World(tmp_path)
    assert world.run_alone("g1", "/out/1", "local_hit") == "hit", "the first claims it"
    world.now += 5.0
    assert world.run_alone("g2", "/out/2", None) == "kache_evidence_missing", (
        "the second has none left"
    )


def test_a_group_that_never_ran_leaves_no_state(tmp_path: Path) -> None:
    """A discarded group is forgotten and cannot be a peer."""
    world = _World(tmp_path)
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
    world = _World(tmp_path)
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
    world = _World(tmp_path)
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
    world = _World(tmp_path)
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


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_shared_directory_cannot_identify_a_miss(
    tmp_path: Path, order: tuple[str, str]
) -> None:
    """Neither completion order identifies the writer of shared outputs."""
    world = _World(tmp_path)
    for group in ("a", "b"):
        world.admit(group, "/shared")
    world.write("miss", out="/shared")
    world.write("local_hit")
    assert [world.end(group) for group in order] == ["kache_ambiguous"] * 2, (
        "the shared directory proves neither identity"
    )


def test_ambiguous_hit_is_not_a_later_requests_evidence(tmp_path: Path) -> None:
    """A later request inside the slack cannot inherit an unclaimed hit."""
    world = _World(tmp_path)
    world.admit("a", "/a")
    world.admit("b", "/b")
    world.write("local_hit")
    for group in ("a", "b"):
        assert world.end(group) == "kache_ambiguous", "no unique writer"
    world.now += 0.25
    assert world.run_alone("c", "/c", None) == "kache_ambiguous", "still contested"


def test_damaged_log_withholds_every_overlapping_request(tmp_path: Path) -> None:
    """A valid foreign event cannot replace missing evidence for either group."""
    world = _World(tmp_path)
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
    world = _World(tmp_path)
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
    world = _World(tmp_path)
    request = _entry("a", "/a", "fixture", "/work").request
    argv = request.argv if has_runtime else ("rustc", "@args")
    env = {"KACHE_RUNTIME_DIR": str(tmp_path)} if has_runtime else {}
    world.labels.compose_and_reserve(argv, env, "a", request.cwd)
    world.admit("b", "/b")
    world.write("local_hit")
    assert {group: world.end(group) for group in order} == {
        "a": "kache_evidence_missing",
        "b": "kache_ambiguous",
    }, "neither request owns the hit uniquely"
